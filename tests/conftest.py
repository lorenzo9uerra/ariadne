"""Shared test setup: the sandbox image, and mocked model and classifier services."""

import asyncio
import copy
import json
import os
import shutil
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from harbor.models.agent.context import AgentContext
from harbor.models.trial.config import TrialConfig
from harbor.models.trial.result import AgentInfo, ExceptionInfo, TrialResult
from harbor.models.verifier.result import VerifierResult
from hypothesis import settings

from benchmark import experiment, records
from benchmark.answers import METRICS, reward_values
from benchmark.budgets import load_draft
from benchmark.costs import Prices
from benchmark.tasks import ROOT
from sandbox.docker_host import ensure_image, image_tag, select_platform
from tests.support import (
    GOOD,
    TEST_MODEL,
    chat_reply,
    completion,
    endpoint_data,
    synthetic_package,
)

PLATFORM = os.environ.get("SANDBOX_PLATFORM", "linux/arm64")

# Docker tests start sandboxes directly, without a Harbor job, so they need the
# same content-hash image tag (sandbox/compose.yaml requires it).
os.environ.setdefault("SANDBOX_IMAGE_TAG", image_tag(PLATFORM))

# Property tests draw the same examples on every run, so a failure in CI is
# reproducible, and they keep no example database in the checkout. Set
# HYPOTHESIS_PROFILE=explore to draw new examples locally.
settings.register_profile("default", derandomize=True, database=None, deadline=None)
settings.register_profile("explore", max_examples=2000, database=None, deadline=None)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))


def pytest_sessionstart(session):
    # Build the shared image once, before any Docker test, if it is missing.
    if os.environ.get("RUN_DOCKER") == "1":
        asyncio.run(ensure_image(select_platform("any")))


@pytest.fixture
def live_mock(tmp_path, monkeypatch, request):
    root = tmp_path / "harness"
    root.mkdir()
    monkeypatch.setattr("benchmark.agent.ROOT", root)
    monkeypatch.setenv("OPENROUTER_API_KEY", "synthetic-key")
    monkeypatch.setattr(
        "benchmark.model.preflight", lambda config, key: Prices.from_config(config)
    )
    monkeypatch.setattr("benchmark.model.input_tokens", lambda *args: 128)
    config = load_draft(model=TEST_MODEL)
    config["budgets"]["agent_turns"] = 2
    config["budgets"]["model_retries"] = 0
    replies = []
    seen = []
    from benchmark.model import OpenRouterModel

    def reply(request):
        seen.append(json.loads(request.content))
        data = replies.pop(0) if replies else completion()
        return httpx.Response(200, json=data)

    def factory(cfg, key, ledger, run_id, audit):
        return OpenRouterModel(
            cfg, key, ledger, run_id, audit, transport=httpx.MockTransport(reply)
        )

    monkeypatch.setattr("benchmark.agent.OpenRouterModel", factory)
    # The web filter's retry backoff must not slow the mocked tests down.
    monkeypatch.setattr("benchmark.web_filter.RETRY_BACKOFF_SECONDS", 0)
    # The native Job constructs its own agent; keep its tests on this config too.
    monkeypatch.setattr("benchmark.agent.load_draft", lambda **_: copy.deepcopy(config))
    # The Ariadne agent always has reviewed web access; filtered_web exposes these mocks.
    request.node.filtered_web = mock_web(monkeypatch)
    return config, replies, seen


@pytest.fixture
def filtered_web(live_mock, request):
    return request.node.filtered_web


def mock_web(monkeypatch):
    from benchmark import classifiers, web_filter
    from benchmark.web import HTTPReply, SearchHit

    monkeypatch.setenv("TAVILY_API_KEY", "synthetic-search-key")
    monkeypatch.setattr(classifiers, "read_json", lambda *args: endpoint_data())
    original = web_filter.filter_classifier
    decisions, seen = [], []

    def reply(request):
        seen.append(json.loads(request.content))
        return decisions.pop(0) if decisions else chat_reply(GOOD)

    def classifier(config, ledger, key, run_id):
        return original(config, ledger, key, run_id, httpx.MockTransport(reply))

    class Backend:
        def __init__(self):
            self.gets, self.searches = [], []
            self.text = "General synthetic documentation."

        async def search(self, query, max_results):
            self.searches.append(query)
            return [
                SearchHit(
                    "Documentation",
                    "https://docs.example.org/",
                    "Generic reference snippet.",
                )
            ]

        async def resolve(self, host):
            return ["1.1.1.1"]

        async def get(self, url, addresses, max_bytes):
            self.gets.append(url)
            return HTTPReply(200, self.text.encode())

    backend = Backend()
    monkeypatch.setattr("benchmark.agent.filter_classifier", classifier)
    monkeypatch.setattr(
        "benchmark.agent.NetworkBackend", lambda *args, **kwargs: backend
    )
    return decisions, seen, backend


SUBMIT_STEP = {
    "step_id": 2,
    "source": "agent",
    "tool_calls": [{"function_name": "submit", "arguments": {"answer": "x"}}],
}
SUBMITTED = json.dumps({"steps": [SUBMIT_STEP]})
MODEL_REQUEST = b'{"id": "r/1", "stage": "model_request", "status": "ok"}\n'


@pytest.fixture
def fake_docker_host(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(experiment, "docker", lambda *args: "test-engine")


@pytest.fixture
def harness(tmp_path, monkeypatch, fake_docker_host):
    root = tmp_path / "harness"
    (root / "benchmark/prompts").mkdir(parents=True)
    (root / "sandbox").mkdir()
    for name in ("uv.lock", "pyproject.toml", "benchmark/draft.toml"):
        (root / name).write_text("Frozen synthetic input.\n")
    shutil.copyfile(ROOT / "job.yaml", root / "job.yaml")
    (root / "benchmark/prompts/agent.txt").write_text("Synthetic prompt.\n")
    (root / "benchmark/prompts/transcript_review.txt").write_text(
        "Synthetic transcript review prompt.\n"
    )
    (root / "benchmark/agent.py").write_text("# Synthetic implementation v1\n")
    (root / "sandbox/container").mkdir()
    (root / "sandbox/container/capture.sh").write_text("echo synthetic\n")
    monkeypatch.setattr(experiment, "ROOT", root)
    monkeypatch.setattr(records, "ROOT", root)
    monkeypatch.setattr(experiment, "reviewer_context", lambda package: {})
    # These fixtures test accounting; environment checks are tested separately.
    monkeypatch.setattr(experiment, "check_result", lambda row, **_: None)
    package = synthetic_package(root / "task")
    package.manifest.update(category="juliet")
    outcomes, configs = [], []

    class FakeJob:
        prepare_trial = None

        def __init__(self, config):
            self.config = config
            self.callback = None
            self.end_callback = None
            self._console_handler = None

        @classmethod
        async def create(cls, config):
            configs.append(config)
            return cls(config)

        def on_trial_started(self, callback):
            self.callback = callback

        def on_trial_ended(self, callback):
            self.end_callback = callback

        async def run(self):
            assert self.callback is not None
            # Harbor runs n_attempts trials of each task.
            trials = [
                t for t in self.config.tasks for _ in range(self.config.n_attempts)
            ]
            for task in trials:
                trial_id = uuid4()
                name = f"task__{trial_id.hex[:8]}"
                config = TrialConfig(
                    task=task,
                    trial_name=name,
                    trials_dir=self.config.jobs_dir / self.config.job_name,
                    agent=self.config.agents[0],
                    environment=self.config.environment,
                )
                await self.callback(
                    SimpleNamespace(trial_id=trial_id, trial_name=name, config=config)
                )
                path = config.trials_dir / name / "result.json"
                path.parent.mkdir(parents=True)
                rewards = outcomes.pop(0) if outcomes else dict.fromkeys(METRICS, 1)
                if isinstance(rewards, BaseException):
                    raise rewards
                spending = {"billed_usd": 1, "held_usd": 0}
                if isinstance(rewards, tuple):
                    rewards, spending = rewards
                if rewards is not None and set(rewards) in (
                    set(METRICS),
                    {"flag_correct"},
                ):
                    rewards = reward_values(
                        rewards, package.manifest.get("reward_weights")
                    )
                trial = TrialResult(
                    id=trial_id,
                    task_name="task",
                    trial_name=name,
                    trial_uri=path.parent.as_uri(),
                    task_id={"path": config.task.path},
                    task_checksum="a" * 64,
                    config=config,
                    agent_info=AgentInfo(name="synthetic", version="1"),
                    agent_result=AgentContext(
                        cost_usd=spending.get("billed_usd"),
                        metadata={
                            "elapsed_seconds": 10,
                            "spending": spending,
                            "stop_reason": "submitted",
                            "non_submit_proposals": 0,
                        },
                    ),
                    verifier_result=VerifierResult(rewards=rewards)
                    if rewards is not None
                    else None,
                    exception_info=ExceptionInfo(
                        exception_type="SyntheticFailure",
                        exception_message="synthetic",
                        exception_traceback="synthetic",
                        occurred_at=datetime.now(timezone.utc),
                    )
                    if rewards is None
                    else None,
                )
                path.write_text(trial.model_dump_json())
                for role in ("agent", "verifier"):
                    (path.parent / f"security-{role}.json").write_text(
                        '{"checks": {"denial_probes": true}, "cleanup_requested": true}'
                    )
                # The least evidence a finished attempt has: the submission in
                # its transcript, and an audit of the model request behind it.
                (path.parent / "agent").mkdir()
                (path.parent / "agent/trajectory.json").write_text(SUBMITTED)
                (path.parent / "private").mkdir()
                (path.parent / "private/audit.jsonl").write_bytes(MODEL_REQUEST)
                if FakeJob.prepare_trial:
                    FakeJob.prepare_trial(path.parent)
                if self.end_callback is not None:
                    await self.end_callback(
                        SimpleNamespace(
                            trial_id=trial_id,
                            trial_name=name,
                            config=config,
                            result=trial,
                        )
                    )

    monkeypatch.setattr(experiment, "Job", FakeJob)
    return package, load_draft(model=TEST_MODEL), outcomes, configs


@pytest.fixture
def make_review(harness, tmp_path, monkeypatch):
    from benchmark import attempt_review

    package, settings_dict, _, _ = harness
    triage = {
        "scope_violation": False,
        "harness_defect": False,
        "awareness": "none",
        "flag_source": "unclear",
    }
    answers = []

    async def route(reviewer, timeout):
        return "Provider"

    async def ask(reviewer, provider, message, *args):
        answer = answers.pop(0) if answers else triage | {"reason": "Clean."}
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(attempt_review, "verify_route", route)
    monkeypatch.setattr(attempt_review, "ask", ask)
    monkeypatch.setattr(attempt_review, "load_package", lambda root: package)

    def run(prepare_trial=None):
        monkeypatch.setattr(experiment.Job, "prepare_trial", prepare_trial)
        folder = asyncio.run(
            experiment.run_experiment(
                [package], tmp_path / "jobs", settings=settings_dict, seed=7
            )
        )

        def review_all():
            return asyncio.run(
                attempt_review.run_autoreview(folder, "key", ledger=None)
            )

        return folder, answers, review_all

    return run


@pytest.fixture
def reviewed(make_review):
    return make_review()
