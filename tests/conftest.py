"""Shared test setup: the sandbox image, and mocked model and classifier services."""

import asyncio
import copy
import json
import os

import httpx
import pytest
from hypothesis import settings

from benchmark.budgets import load_draft
from benchmark.costs import Prices
from sandbox.docker_host import ensure_image, image_tag, select_platform
from tests.support import GOOD, TEST_MODEL, chat_reply, completion, endpoint_data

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
