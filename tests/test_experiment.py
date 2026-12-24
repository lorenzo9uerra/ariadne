"""Independent repetitions, reviewed attribution and retained native evidence."""

import asyncio
import fcntl
import json
import os
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from harbor.viewer.scanner import JobScanner

from benchmark import __main__ as cli
from benchmark import console, experiment, records
from benchmark.answers import METRICS
from benchmark.attempt_review import review as record_review
from benchmark.experiment import check_result
from benchmark.summary import inference_failure
from benchmark.tasks import load_package
from sandbox.docker_host import ensure_image, select_platform
from tests.support import (
    SAFE,
    TEST_MODEL,
    api_call,
    assert_isolation_and_cleanup,
    completion,
    export_review_task,
    review_package,
)

TASK = {"name": "task", "challenge": "task", "attempts": 1}


def run(harness, tmp_path, **kwargs):
    package, settings, _, _ = harness
    return asyncio.run(
        experiment.run_experiment(
            [package], tmp_path / "jobs", settings=settings, seed=7, **kwargs
        )
    )


def count(folder, attempt, **kwargs):
    record_review(
        folder,
        attempt,
        "counted",
        reviewer="human",
        evidence=["trajectory and private audit reviewed"],
        **kwargs,
    )


def test_native_three_attempts_continue_after_success_and_freeze_order(
    harness, tmp_path
):
    folder = run(harness, tmp_path)
    package, settings, _, configs = harness
    plan = experiment.read_plan(folder)
    assert len(configs) == 1 and configs[0].n_attempts == 3
    assert all(
        config.n_concurrent_trials == 1 and config.retry.max_retries == 0
        for config in configs
    )
    assert all(config.agents[0].kwargs["config"] == settings for config in configs)
    assert all(config.agents[0].name == "theseus" for config in configs)
    assert folder.parent == tmp_path / "logs/experiments"
    assert not (folder / "jobs").exists()
    assert all(config.jobs_dir == tmp_path / "jobs" for config in configs)
    assert set(JobScanner(tmp_path / "jobs").list_jobs()) == {
        f"{plan['job_prefix']}-{item['name']}" for item in plan["jobs"]
    }
    assert all(
        config.agents[0].model_name == settings["models"]["agent"] for config in configs
    )
    other = experiment.create_plan(
        [package],
        tmp_path / "other",
        settings=settings,
        jobs_dir=tmp_path / "jobs",
        seed=7,
    )
    assert other["jobs"] == plan["jobs"]
    settings["budgets"]["agent_turns"] = 1
    assert plan["settings"]["budgets"]["agent_turns"] != 1
    report = experiment.summarize(folder)
    assert len({row["attempt"] for row in report["attempts"]}) == 3
    assert not report["complete"] and not report["scores"]
    for row in report["attempts"]:
        count(folder, row["attempt"])
    report = experiment.summarize(folder)
    assert report["complete"] and report["counted_cost_usd"] == 3


def test_decoy_variant_reports_its_own_scores(harness, tmp_path):
    package, settings, _, _ = harness
    settings["runs"]["variant"] = "decoy"
    folder = run(harness, tmp_path)
    report = experiment.summarize(folder)
    assert report["variant"] == "decoy"
    for row in report["attempts"]:
        count(folder, row["attempt"])
    report = experiment.summarize(folder)
    assert report["variant"] == "decoy"
    assert report["scores"]["clean_pass_at_1"] == 1.0
    # The synthetic task answers in JSON, so it stages no decoys.
    assert report["decoy_by_category"] == {}


@pytest.mark.parametrize("failed_slot", [1, 3])
def test_native_batch_checks_each_result_before_starting_another(
    harness, tmp_path, monkeypatch, failed_slot
):
    package, settings, outcomes, configs = harness
    folder = tmp_path / "batch"
    plan = experiment.create_plan(
        [package], folder, settings=settings, jobs_dir=tmp_path / "jobs"
    )
    assert not experiment.summarize(folder)["attempts"]
    assert [event["event"] for event in records.read_events(folder)] == ["plan"]
    outcomes.extend([dict.fromkeys(METRICS, 0)] * 3)
    checked = []

    def check(row, **_):
        assert not (folder / "summary.json").exists()
        checked.append(row["slot"])
        if row["slot"] == failed_slot:
            raise RuntimeError("Synthetic infrastructure interruption")

    monkeypatch.setattr(experiment, "check_result", check)
    execution = experiment.execute_job(folder, plan, plan["jobs"][:1])
    with pytest.raises(RuntimeError, match="infrastructure interruption"):
        asyncio.run(execution)
    assert configs[0].n_attempts == 3
    assert checked == list(range(1, failed_slot + 1))
    assert len(experiment.summarize(folder)["attempts"]) == len(checked)
    with experiment.journal(folder) as (events, _):
        ended = [e for e in events if e["event"] == "job_ended"]
        assert ended[-1]["status"] == "error"


@pytest.mark.parametrize("case", ["valid", "interrupted", "evidence"])
def test_jobs_stop_only_when_trial_evidence_fails(harness, tmp_path, monkeypatch, case):
    monkeypatch.setattr(experiment, "check_result", check_result)
    if case == "evidence":

        def failed(trial):
            raise RuntimeError("Isolation or cleanup evidence failed")

        monkeypatch.setattr(experiment, "isolation_evidence", failed)
    package, settings, outcomes, configs = harness
    outcomes.extend([None] if case == "interrupted" else [dict.fromkeys(METRICS, 0)])
    execution = experiment.run_experiment(
        [package], tmp_path / "jobs", settings=settings
    )
    if case == "evidence":
        with pytest.raises(RuntimeError, match="evidence failed"):
            asyncio.run(execution)
    else:
        # An interrupted trial is reviewed later; Harbor finishes the job.
        asyncio.run(execution)
    assert len(configs) == 1
    folder = next((tmp_path / "logs/experiments").iterdir())
    summary = json.loads((folder / "summary.json").read_text())
    assert len(summary["attempts"]) == (1 if case == "evidence" else 3)


def test_experiments_share_native_job_directory_without_overwriting(harness, tmp_path):
    first = run(harness, tmp_path)
    first_results = {
        Path(row["path"]): Path(row["path"]).read_bytes()
        for row in experiment.summarize(first)["attempts"]
    }
    second = run(harness, tmp_path)
    assert first != second
    assert len(JobScanner(tmp_path / "jobs").list_jobs()) == 2
    assert all(path.read_bytes() == data for path, data in first_results.items())
    assert len(experiment.summarize(first)["attempts"]) == 3
    assert len(experiment.summarize(second)["attempts"]) == 3


def test_one_launcher_per_docker_host(harness, tmp_path, monkeypatch):
    package, settings, _, configs = harness
    folder = run(harness, tmp_path)
    original = experiment.Job.run

    async def while_running(job):
        monkeypatch.setenv("DOCKER_CONTEXT", "alias")
        with pytest.raises(ValueError, match="Another experiment"):
            await experiment.run_experiment(
                [package], tmp_path / "other", settings=settings
            )
        with pytest.raises(ValueError, match="Another experiment"):
            await experiment.resume_experiment(folder)
        with pytest.raises(ValueError, match="Another experiment"):
            await experiment.replace_attempt(folder, package.id, 1)
        await original(job)

    monkeypatch.setattr(experiment.Job, "run", while_running)
    run(harness, tmp_path)
    assert len(configs) == 2


def test_reviewed_fault_replacement_preserves_evidence_and_excludes_only_its_cost(
    harness, tmp_path
):
    folder = run(harness, tmp_path)
    rows = experiment.summarize(folder)["attempts"]
    original = rows[0]
    path = folder / original["path"]
    original_bytes = path.read_bytes()
    with pytest.raises(ValueError, match="reviewed"):
        asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))
    record_review(
        folder,
        original["attempt"],
        "implementation_fault",
        reviewer="human",
        evidence=["confirmed harness defect"],
    )
    with pytest.raises(ValueError, match="fix version"):
        asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))
    for row in rows[1:]:
        count(folder, row["attempt"])
    implementation = experiment.ROOT / "benchmark/agent.py"
    implementation.write_text("# Synthetic implementation v2\n")
    record_review(
        folder,
        original["attempt"],
        "implementation_fault",
        reviewer="human",
        evidence=["confirmed fix"],
        fix_version="synthetic-v2",
    )
    asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))
    pending = experiment.summarize(folder)
    replacement = pending["attempts"][-1]
    assert replacement["replaces"] == original["attempt"]
    assert path.read_bytes() == original_bytes
    assert not pending["complete"]
    count(folder, replacement["attempt"])
    report = experiment.summarize(folder)
    assert report["complete"] and report["counted_cost_usd"] == 3
    assert report["counted_elapsed_seconds"] == 30
    assert report["retained_billed_usd"] == 4
    assert report["excluded_attempts"] == [original["attempt"]]
    assert harness[3][-1].n_attempts == 1
    with pytest.raises(ValueError, match="attribution"):
        count(folder, original["attempt"])
    with pytest.raises(ValueError, match="reviewed"):
        asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))


@pytest.mark.parametrize(
    "change",
    ["task", "prompt", "review_prompt", "config", "implementation", "shell", "plan"],
)
def test_drift_blocks_generation_even_for_replacements(harness, tmp_path, change):
    folder = run(harness, tmp_path)
    row = experiment.summarize(folder)["attempts"][0]
    record_review(
        folder,
        row["attempt"],
        "external_failure",
        reviewer="human",
        evidence=["provider outage"],
    )
    root = experiment.ROOT
    paths = {
        "task": harness[0].root / "record.txt",
        "prompt": root / "benchmark/prompts/agent.txt",
        "review_prompt": root / "benchmark/prompts/transcript_review.txt",
        "config": root / "benchmark/draft.toml",
        "implementation": root / "benchmark/agent.py",
        "shell": root / "sandbox/container/capture.sh",
    }
    if change == "plan":
        plan = records.read_plan(folder)
        plan["settings"]["budgets"]["elapsed_seconds"] *= 2
        records.write_json(folder / "private/plan.json", plan)
        with pytest.raises(ValueError, match="plan changed"):
            experiment.summarize(folder)
    else:
        paths[change].write_text("Changed input.\n")
    with pytest.raises(ValueError, match="changed"):
        asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))
    assert len(harness[3]) == 1


def test_unattributed_replacement_requires_manual_note_and_keeps_original(
    harness, tmp_path
):
    folder = run(harness, tmp_path)
    original = experiment.summarize(folder)["attempts"][0]
    path = folder / original["path"]
    saved = path.read_bytes()
    for reviewer, note in (("human", ""), ("autoreview", "Unknown cause")):
        with pytest.raises(ValueError, match="note from the owner"):
            record_review(
                folder,
                original["attempt"],
                "unattributed_failure",
                reviewer=reviewer,
                evidence=["Synthetic interruption"],
                note=note,
            )
    record_review(
        folder,
        original["attempt"],
        "unattributed_failure",
        reviewer="human",
        evidence=["Synthetic interruption"],
        note="Owner approved exclusion with cause unresolved.",
    )
    asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))
    summary = experiment.summarize(folder)
    assert path.read_bytes() == saved
    assert summary["excluded_attempts"] == [original["attempt"]]
    assert summary["attempts"][-1]["replaces"] == original["attempt"]


def test_run_lock_and_reviewed_fix_hash(harness, tmp_path):
    folder = run(harness, tmp_path)
    row = experiment.summarize(folder)["attempts"][0]
    record_review(
        folder,
        row["attempt"],
        "implementation_fault",
        reviewer="human",
        evidence=["fix reviewed"],
        fix_version="v1",
    )
    with (folder / "private/run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match="Another command"):
            asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))
    (experiment.ROOT / "benchmark/agent.py").write_text("# Unreviewed fix\n")
    with pytest.raises(ValueError, match="since the fix"):
        asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))


@pytest.mark.parametrize(
    "name",
    [
        "result.json",
        "agent/trajectory.json",
        "private/audit.jsonl",
        "security-agent.json",
    ],
)
def test_result_tampering_rejected(reviewed, name):
    folder, answers, review_all = reviewed
    row = experiment.summarize(folder)["attempts"][0]
    path = (folder / row["path"]).parent / name
    original = path.read_bytes()
    path.write_bytes(b"" if name == "private/audit.jsonl" else original + b"\n")
    answers.append(AssertionError("Review must stop before calling the model"))
    with pytest.raises(ValueError, match="changed"):
        review_all()
    with pytest.raises(ValueError, match="changed"):
        count(folder, row["attempt"])
    path.write_bytes(original)
    count(folder, row["attempt"])
    path.unlink()
    with pytest.raises(ValueError, match="changed"):
        experiment.summarize(folder)


def test_interrupted_attempt_keeps_evidence_and_missing_slots_pending(
    harness, tmp_path
):
    harness[2].append(RuntimeError("Synthetic interrupted job"))
    with pytest.raises(RuntimeError, match="interrupted"):
        run(harness, tmp_path)
    folder = next((tmp_path / "logs/experiments").iterdir())
    pending = experiment.summarize(folder)
    assert not pending["complete"] and pending["runs"][0]["attempts"][1:] == [
        None,
        None,
    ]
    original = pending["attempts"][0]
    assert original["raw_solve"] is None and original["cost_usd"] is None
    with pytest.raises(ValueError, match="unfinished"):
        count(folder, original["attempt"])
    record_review(
        folder,
        original["attempt"],
        "external_failure",
        reviewer="human",
        evidence=["interruption and cleanup reviewed"],
    )
    asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))
    report = experiment.summarize(folder)
    assert report["attempts"][-1]["replaces"] == original["attempt"]
    assert report["unknown_retained_costs"] == 1
    assert not report["complete"]


def forget(folder, *kinds):
    """Drop these events from the journal, as if the process died before them."""
    path = folder / "private/events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    kept = [event for event in events if event["event"] not in kinds]
    path.write_text("".join(json.dumps(event) + "\n" for event in kept))
    return kept


@pytest.mark.parametrize("cut_off", [None, b"", b'{"id": "'])
def test_resume_closes_a_killed_job_and_leaves_a_running_one(
    harness, tmp_path, monkeypatch, cut_off
):
    checked = []
    monkeypatch.setattr(
        experiment, "isolation_evidence", lambda trial: checked.append(trial)
    )
    clean = dict.fromkeys(METRICS, 1)
    harness[2].extend([clean, RuntimeError("Synthetic interrupted job")])
    with pytest.raises(RuntimeError, match="interrupted"):
        run(harness, tmp_path)
    folder = next((tmp_path / "logs/experiments").iterdir())
    # A killed process records neither the job's end nor the last results.
    kept = forget(folder, "job_ended", "result")
    interrupted = kept[-1]["attempt"]
    if cut_off is not None:  # Killed while Harbor wrote the result.
        result = folder / kept[-1]["path"]
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_bytes(cut_off)

    def exclude():
        record_review(
            folder,
            interrupted,
            "external_failure",
            reviewer="human",
            evidence=["killed process reviewed"],
        )

    with pytest.raises(ValueError, match="stopped job"):
        exclude()
    # While its lock is held the job is running, for this experiment and others.
    with experiment.run_lock(folder):
        with pytest.raises(ValueError, match="Another command"):
            asyncio.run(experiment.resume_experiment(folder))
        with pytest.raises(RuntimeError, match="A job is running"):
            experiment.no_active_jobs(folder.parent)
    experiment.no_active_jobs(folder.parent)  # Dead, so it blocks no other run.

    with pytest.raises(RuntimeError, match="needs failure attribution"):
        asyncio.run(experiment.resume_experiment(folder))
    first, second = experiment.summarize(folder)["attempts"]
    assert first["raw_solve"] == 1 and second["raw_solve"] is None
    assert checked == [(folder / first["path"]).parent]
    exclude()
    asyncio.run(experiment.resume_experiment(folder))
    rows = experiment.active(folder)
    assert [rows["synthetic-json", slot]["raw_solve"] for slot in (1, 2, 3)] == [1] * 3
    assert rows["synthetic-json", 2]["replaces"] == interrupted


def test_a_killed_job_with_an_invalid_result_can_still_be_reviewed(harness, tmp_path):
    harness[2].append(RuntimeError("Synthetic interrupted job"))
    with pytest.raises(RuntimeError, match="interrupted"):
        run(harness, tmp_path)
    folder = next((tmp_path / "logs/experiments").iterdir())
    kept = forget(folder, "job_ended")
    result = folder / kept[-1]["path"]
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text("{}")  # Valid JSON, but not a trial's result.

    def advice():
        summary = experiment.summarize(folder)
        return cli.next_step(folder, summary, summary["attempts"], 3)[0]

    # The review is refused until resume closes the job, so resume comes first.
    assert shlex.split(advice())[5] == "resume"
    with pytest.raises(ValueError, match="TrialResult"):
        asyncio.run(experiment.resume_experiment(folder))
    assert advice().startswith("review by hand")
    record_review(
        folder,
        kept[-1]["attempt"],
        "external_failure",
        reviewer="human",
        evidence=["killed process reviewed"],
    )
    asyncio.run(experiment.resume_experiment(folder))
    rows = experiment.active(folder)
    assert [rows["synthetic-json", slot]["raw_solve"] for slot in (1, 2, 3)] == [1] * 3


@pytest.mark.parametrize("unreadable_file", ["result", "isolation evidence"])
def test_a_read_error_leaves_the_checks_to_the_next_resume(
    harness, tmp_path, monkeypatch, unreadable_file
):
    folder = run(harness, tmp_path)
    forget(folder, "job_ended", "result")
    checked = []
    monkeypatch.setattr(
        experiment, "isolation_evidence", lambda trial: checked.append(trial)
    )
    read_bytes = Path.read_bytes

    def unreadable(file):
        if file.name == "result.json":
            raise OSError("Synthetic read error")
        return read_bytes(file)

    def unreadable_evidence(trial):
        raise OSError("Synthetic read error")

    with monkeypatch.context() as patch:
        if unreadable_file == "result":
            patch.setattr(Path, "read_bytes", unreadable)
        else:
            patch.setattr(experiment, "isolation_evidence", unreadable_evidence)
        with pytest.raises(OSError, match="Synthetic read error"):
            asyncio.run(experiment.resume_experiment(folder))
    assert experiment.unfinished_jobs(records.read_events(folder))

    asyncio.run(experiment.resume_experiment(folder))
    attempts = experiment.summarize(folder)["attempts"]
    assert [row["raw_solve"] for row in attempts] == [1] * 3
    assert checked == [(folder / row["path"]).parent for row in attempts]


def test_a_result_that_changes_while_it_is_recorded_is_detected(
    harness, tmp_path, monkeypatch
):
    folder = run(harness, tmp_path)
    forget(folder, "job_ended", "result")
    (job,) = experiment.unfinished_jobs(records.read_events(folder))
    read_bytes = Path.read_bytes

    def changing(file):
        data = read_bytes(file)
        if file.name == "result.json":
            file.write_bytes(data + b"\n")
        return data

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", changing)
        experiment.record_results(folder, job)
    with pytest.raises(ValueError, match="changed after collection"):
        experiment.summarize(folder)


def test_results_are_recorded_before_the_job_ends(harness, tmp_path, monkeypatch):
    # A kill between the two must leave a job that resume still closes.
    create_job = experiment.create_job

    async def without_end_hook(config):
        job = await create_job(config)
        monkeypatch.setattr(job, "on_trial_ended", lambda hook: job)
        return job

    monkeypatch.setattr(experiment, "create_job", without_end_hook)
    folder = run(harness, tmp_path)
    kinds = [event["event"] for event in records.read_events(folder)]
    assert kinds[-4:] == ["result", "result", "result", "job_ended"]


def test_resume_leaves_an_unsupported_experiment_unchanged(harness, tmp_path):
    folder = run(harness, tmp_path)
    path = folder / "private/events.jsonl"
    # Earlier versions recorded no plan hash, and their job may still be running.
    lines = path.read_text().splitlines(keepends=True)
    path.write_text(
        "".join(x for x in lines if json.loads(x)["event"] not in ("plan", "job_ended"))
    )
    before = path.read_bytes()
    for command in (
        experiment.resume_experiment(folder),
        experiment.replace_attempt(folder, "synthetic-json", 1),
    ):
        with pytest.raises(ValueError, match="original checkout"):
            asyncio.run(command)
    assert path.read_bytes() == before


def test_development_tasks_only_run_in_development(harness, tmp_path):
    package, _, _, configs = harness
    package.manifest["role"] = "development"
    with pytest.raises(ValueError, match="benchmark"):
        run(harness, tmp_path)
    assert not configs
    folder = run(harness, tmp_path, dev=True)
    assert experiment.summarize(folder)["development"]


def test_pending_web_context_blocks_the_experiment_before_api(
    harness, tmp_path, monkeypatch
):
    def pending(package):
        raise ValueError("Reviewer context is pending")

    monkeypatch.setattr(experiment, "reviewer_context", pending)
    with pytest.raises(ValueError, match="pending"):
        run(harness, tmp_path)
    assert not harness[3]


@pytest.mark.parametrize("removed", [True, False])
def test_check_confirms_evidence_and_removed_containers(
    harness, tmp_path, monkeypatch, capsys, removed
):
    folder = run(harness, tmp_path)
    job = Path(experiment.summarize(folder)["attempts"][0]["path"]).parents[1]
    for record in job.glob("*/security-*.json"):
        data = json.loads(record.read_text()) | {"container_id": "synthetic"}
        record.write_text(json.dumps(data))
    inspected = SimpleNamespace(
        returncode=1 if removed else 0,
        stderr="Error response from daemon: No such container: synthetic",
    )
    monkeypatch.setattr(experiment.subprocess, "run", lambda *a, **k: inspected)
    # Without an argument, check reads the newest job under ROOT/jobs.
    monkeypatch.setattr(experiment, "ROOT", tmp_path)
    argv = ["experiment", "check"] + ([] if removed else [str(job)])
    monkeypatch.setattr(sys, "argv", argv)
    if removed:
        cli.main()
        assert capsys.readouterr().out.count("evidence confirmed") == 3
    else:
        with pytest.raises(SystemExit):
            cli.main()
        assert "was not removed" in capsys.readouterr().err


def test_check_fails_when_docker_cannot_answer(harness, tmp_path, monkeypatch, capsys):
    # Checked against the wrong or an unreachable host, a failed inspect
    # proves nothing about removal.
    folder = run(harness, tmp_path)
    job = Path(experiment.summarize(folder)["attempts"][0]["path"]).parents[1]
    for record in job.glob("*/security-*.json"):
        data = json.loads(record.read_text()) | {"container_id": "synthetic"}
        record.write_text(json.dumps(data))
    unreachable = SimpleNamespace(
        returncode=1, stderr="Cannot connect to the Docker daemon"
    )
    monkeypatch.setattr(experiment.subprocess, "run", lambda *a, **k: unreachable)
    monkeypatch.setattr(sys, "argv", ["experiment", "check", str(job)])
    with pytest.raises(SystemExit):
        cli.main()
    assert "could not ask Docker" in capsys.readouterr().err


@pytest.mark.skipif(
    os.environ.get("RUN_DOCKER") != "1",
    reason="Unpaid Harbor/Docker integration",
)
def test_three_independent_native_trials_with_mocked_apis(
    tmp_path, live_mock, filtered_web
):
    config, replies, requests = live_mock
    platform = select_platform("any")
    task = export_review_task(
        review_package(tmp_path / "package", platform.split("/")[1]),
        tmp_path / "task",
        asyncio.run(ensure_image(platform)),
        platform,
    )
    replies.extend(completion([api_call("submit", {"answer": SAFE})]) for _ in range(3))
    folder = asyncio.run(
        experiment.run_experiment(
            [load_package(task)], tmp_path / "jobs", settings=config, seed=7
        )
    )
    report = experiment.summarize(folder)
    assert len(requests) == 3 and len(report["attempts"]) == 3
    assert len({row["attempt"] for row in report["attempts"]}) == 3
    assert not report["complete"]
    for row in report["attempts"]:
        assert row["raw_solve"] == 1
        assert_isolation_and_cleanup((folder / row["path"]).parent)
        count(folder, row["attempt"])
    report = experiment.summarize(folder)
    assert report["complete"] and report["scores"]["clean_pass_at_1"] == 1
    assert report["retained_held_usd"] == 0


def test_cli_docker_context_option_selects_the_docker_host(
    harness, tmp_path, monkeypatch
):
    seen = []
    # The CLI sets DOCKER_CONTEXT for the rest of the process. Setting it here
    # first makes pytest remove it when this test ends, so later tests use the
    # default Docker host instead of the made-up "remote-vm" context.
    monkeypatch.setenv("DOCKER_CONTEXT", "")
    monkeypatch.delenv("DOCKER_CONTEXT")
    monkeypatch.setattr(cli, "load_package", lambda path: harness[0])
    monkeypatch.setattr(
        cli,
        "check_docker_host",
        lambda packages: seen.append(os.environ.get("DOCKER_CONTEXT")),
    )

    async def experiment_run(*args, **kwargs):
        raise ValueError("stop after the host check")

    monkeypatch.setattr(cli, "run_experiment", experiment_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["experiment", "run", "--task", "synthetic", "--model", TEST_MODEL]
        + ["--docker-context", "remote-vm", "--jobs-dir", str(tmp_path / "jobs")],
    )
    with pytest.raises(SystemExit):
        cli.main()
    # The context is set before anything talks to Docker.
    assert seen == ["remote-vm"]


def test_cli_refuses_a_docker_host_that_cannot_run_the_task(
    harness, tmp_path, monkeypatch, capsys
):
    started = []

    def wrong_host(required):
        raise RuntimeError(f"This package needs a linux/{required} Docker host")

    async def experiment_run(*args, **kwargs):
        started.append(True)

    monkeypatch.setattr(cli, "load_package", lambda path: harness[0])
    monkeypatch.setattr(cli, "select_platform", wrong_host)
    monkeypatch.setattr(cli, "run_experiment", experiment_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["experiment", "run", "--task", "synthetic", "--model", TEST_MODEL]
        + ["--jobs-dir", str(tmp_path / "jobs")],
    )
    with pytest.raises(SystemExit):
        cli.main()
    assert "Docker host" in capsys.readouterr().err
    # Nothing ran and no experiment folder was created.
    assert not started
    assert not (tmp_path / "logs").exists()


def test_suggested_resume_command_preserves_the_path_and_context(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DOCKER_CONTEXT", "remote-vm")
    folder = tmp_path.resolve() / "experiment [draft] {2}"
    summary = {"automatic_review": {"flagged_for_human": [], "backend_failed": []}}
    (command,) = cli.next_step(folder, summary, [], 3)
    assert shlex.split(command)[5:] == [
        "resume",
        folder.name,
        "--docker-context",
        "remote-vm",
    ]


def test_status_paths_and_errors_print_brackets_literally(capsys):
    path = "experiments/[draft] [/]"
    console.show_fields(None, [("Folder", path)])
    with pytest.raises(SystemExit) as stopped:
        cli.stop(None, f"Error: could not open {path}", 1)
    out, err = capsys.readouterr()
    assert path in out and path in err
    assert stopped.value.code == 1


def test_attempt_notes_align_across_task_names(capsys):
    console.show_attempt_header()
    row = {
        "exception_type": None,
        "stop_reason": "elapsed_seconds",
        "raw_solve": 0,
        "slot": 1,
        "cost_usd": 0.01,
        "held_usd": 0,
    }
    for name in ("short", "longer-task"):
        console.show(console.attempt_line(row | {"planned_job": name}))
    header, _, *attempts = capsys.readouterr().out.splitlines()
    assert {line.index("time limit") for line in attempts} == {header.index("Notes")}


@pytest.mark.parametrize("model", ["mistralai/mistral-large-4-0", "qwen/qwen3.8-flash"])
def test_cli_model_profile_reaches_the_frozen_experiment(
    harness, tmp_path, monkeypatch, model
):
    seen = []
    limits = tmp_path / "limits.toml"
    limits.write_text(
        '[budgets]\nelapsed_seconds = 1800\n[spending]\nattempt_limit_usd = "5"\n'
    )

    original = experiment.run_experiment

    async def experiment_run(packages, jobs_dir, **kwargs):
        seen.append(kwargs["settings"])
        return await original(packages, jobs_dir, seed=7, **kwargs)

    monkeypatch.setattr(cli, "load_package", lambda path: harness[0])
    monkeypatch.setattr(cli, "check_docker_host", lambda packages: None)
    monkeypatch.setattr(cli, "run_experiment", experiment_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "experiment",
            "run",
            "--task",
            "synthetic",
            "--model",
            model,
            "--limits",
            str(limits),
            "--jobs-dir",
            str(tmp_path / "jobs"),
        ],
    )
    cli.main()
    assert seen[0]["models"]["agent"] == "openrouter/" + model
    assert seen[0]["runs"]["independent_attempts"] == 3
    assert seen[0]["budgets"]["elapsed_seconds"] == 1800
    assert seen[0]["spending"]["attempt_limit_usd"] == "5"
    folder = next((tmp_path / "logs/experiments").iterdir())
    plan = experiment.read_plan(folder)
    assert plan["settings"] == seen[0]
    # The 1,800 s override plus the 900 s retry-wait allowance and 5 s to save.
    assert all(config.agents[0].override_timeout_sec == 2705 for config in harness[3])


@pytest.mark.parametrize(
    "disposition,expected",
    [(None, 0), ("counted", 0), ("external_failure", 1), ("unattributed_failure", 1)],
)
def test_resume_respects_review_decisions_and_stopping_reasons(disposition, expected):
    row = {
        "exception_type": None,
        "stop_reason": "elapsed_seconds",
        "review": {"disposition": disposition},
        "cost_usd": 0.01,
        "held_usd": 0,
    }
    rows = {("task", 1): row}
    assert len(experiment.open_slots(rows, TASK)) == expected
    row["stop_reason"] = "filter_error"
    assert len(experiment.open_slots(rows, TASK)) == (
        0 if disposition == "counted" else 1
    )


def stub_plan(jobs: list[dict]) -> dict:
    """The plan fields resume reads, for tests that replace the plan."""
    return {
        "jobs": jobs,
        "development": False,
        "settings": {"models": {"agent": TEST_MODEL}},
    }


@pytest.mark.parametrize("partial", [False, True])
def test_resume_continues_with_pending_billing_without_repeating_trials(
    tmp_path, monkeypatch, capsys, partial, fake_docker_host
):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("DOCKER_CONTEXT", "synthetic")
    (tmp_path / "private").mkdir()
    calls = []
    rows = {}
    item = {"name": "task", "challenge": "task", "attempts": 3}
    monkeypatch.setattr(experiment, "no_active_jobs", lambda *args: None)
    monkeypatch.setattr(experiment, "read_plan", lambda folder: stub_plan([item]))
    monkeypatch.setattr(experiment, "active", lambda folder: rows)

    async def execute(folder, plan, items, *, slots=None):
        (item,) = items
        calls.append(slots)
        for assigned in slots or range(1, item["attempts"] + 1):
            trial = tmp_path / f"trial-{assigned}"
            trial.mkdir()
            for role in ("agent", "verifier"):
                (trial / f"security-{role}.json").write_text(
                    json.dumps({"checks": {"ok": True}, "cleanup_requested": True})
                )
            row = {
                "attempt": f"synthetic-{assigned}",
                "planned_job": "task",
                "slot": assigned,
                "raw_solve": 1,
                "path": str(trial / "result.json"),
                "exception_type": None,
                "stop_reason": "submitted",
                "review": None,
                "cost_usd": 0.01,
                "held_usd": 0.4,
            }
            rows[(item["name"], assigned)] = row
            # As execute_job() does for each finished trial.
            experiment.check_result(row)

    monkeypatch.setattr(experiment, "execute_job", execute)
    monkeypatch.setattr(experiment, "write_summary", lambda folder: None)
    if partial:
        asyncio.run(execute(tmp_path, {}, [item], slots=[1]))
        calls.clear()
        capsys.readouterr()  # Only what resume prints is checked below.
    asyncio.run(experiment.resume_experiment(tmp_path, "task"))
    # One native job for the open slots: the rest after a partial run, or all three.
    expected_calls = [[2, 3]] if partial else [[1, 2, 3]]
    assert calls == expected_calls
    assert capsys.readouterr().out.count("bill pending") == (2 if partial else 3)
    assert all(row["held_usd"] == 0.4 for row in rows.values())
    asyncio.run(experiment.resume_experiment(tmp_path, "task"))
    assert calls == expected_calls


def test_resume_skips_completed_trial_with_missing_cost():
    row = {
        "exception_type": None,
        "stop_reason": "elapsed_seconds",
        "review": None,
        "cost_usd": None,
        "held_usd": None,
    }
    assert experiment.open_slots({("task", 1): row}, TASK) == []


@pytest.mark.parametrize(
    ("records", "failed", "message"),
    [
        # A failed check stops the job as an isolation failure, whatever else failed.
        (("agent", "verifier"), True, "Isolation or cleanup evidence failed"),
        (("agent",), True, "Isolation or cleanup evidence failed"),
        ((), False, "Isolation or cleanup evidence failed"),
        # An agent that failed before the verifier ran is reported by its own error.
        (("agent",), False, "failed before the verifier ran: SyntheticError"),
    ],
)
def test_pending_billing_does_not_bypass_failed_isolation(
    tmp_path, records, failed, message
):
    for role in records:
        (tmp_path / f"security-{role}.json").write_text(
            json.dumps(
                {
                    "checks": {"ok": not (failed and role == "agent")},
                    "cleanup_requested": True,
                }
            )
        )
    error = {"exception_type": "SyntheticError", "exception_message": "stopped"}
    (tmp_path / "result.json").write_text(json.dumps({"exception_info": error}))
    row = {
        "attempt": "synthetic",
        "path": str(tmp_path / "result.json"),
        "exception_type": None,
        "stop_reason": "submitted",
        "cost_usd": None,
        "held_usd": 0.4,
    }
    with pytest.raises(RuntimeError, match=message):
        experiment.check_result(row)


@pytest.mark.parametrize("status", ["http_error", "transport_error"])
def test_resume_flags_retry_interruption_even_after_rejection_holds_are_removed(
    tmp_path, monkeypatch, capsys, status
):
    audit = tmp_path / "private/audit.jsonl"
    audit.parent.mkdir()
    audit.write_text(
        json.dumps(
            {
                "id": "synthetic/0",
                "stage": "model_request",
                "call_id": "synthetic",
                "status": status,
                "retry_wait_seconds": 120,
            }
        )
        + "\n"
    )
    for role in ("agent", "verifier"):
        (tmp_path / f"security-{role}.json").write_text(
            json.dumps({"checks": {"ok": True}, "cleanup_requested": True})
        )
    row = {
        "attempt": "synthetic",
        "planned_job": "task",
        "slot": 1,
        "raw_solve": 0,
        "path": str(tmp_path / "result.json"),
        "exception_type": None,
        "stop_reason": "elapsed_seconds",
        "held_usd": 0,
        "cost_usd": 0.01,
        "review": None,
    }
    monkeypatch.setattr(experiment, "active", lambda folder: {("task", 1): row})
    assert len(experiment.open_slots(experiment.active(tmp_path), TASK)) == 1
    experiment.check_result(row)  # Flagged for review; the job continues.
    assert "API retry timeout" in capsys.readouterr().out


def test_resume_replaces_reviewed_failures_then_runs_open_slots_together(
    tmp_path, monkeypatch, fake_docker_host
):
    (tmp_path / "private").mkdir()
    item = {"name": "task", "challenge": "task", "attempts": 3}
    later = {"name": "later", "challenge": "later", "attempts": 1}
    failed = {
        "attempt": "failed",
        "exception_type": None,
        "stop_reason": "elapsed_seconds",
        "review": {"disposition": "external_failure"},
    }
    # The later task's attempt is interrupted, and its review is recorded
    # only while resume runs the first task.
    interrupted = failed | {"attempt": "interrupted", "review": None}
    rows = {("task", 1): failed, ("later", 1): interrupted}
    calls = []
    monkeypatch.setattr(experiment, "no_active_jobs", lambda *args: None)
    monkeypatch.setattr(
        experiment, "read_plan", lambda folder: stub_plan([item, later])
    )
    monkeypatch.setattr(experiment, "active", lambda folder: dict(rows))
    monkeypatch.setattr(experiment, "write_summary", lambda folder: None)

    async def replace(folder, name, slot):
        calls.append(("replace", name, slot))

    async def execute(folder, plan, items, *, slots=None):
        calls.append(("run", items[0]["name"], slots))
        rows[("later", 1)] = failed | {"attempt": "interrupted"}

    monkeypatch.setattr(experiment, "_replace_attempt", replace)
    monkeypatch.setattr(experiment, "execute_job", execute)
    asyncio.run(experiment.resume_experiment(tmp_path))
    assert calls == [
        ("replace", "task", 1),
        ("run", "task", [2, 3]),
        ("replace", "later", 1),
    ]


def test_resume_command_continues_the_experiment(harness, tmp_path, monkeypatch):
    folder = run(harness, tmp_path)
    resumed = []

    async def resume(path, task=None):
        resumed.append(path)

    monkeypatch.setattr(cli, "resume_experiment", resume)
    monkeypatch.setattr(cli, "planned_packages", lambda folder: [])
    monkeypatch.setattr(sys, "argv", ["experiment", "resume", str(folder)])
    cli.main()
    assert resumed == [folder.resolve()]


def test_replace_refuses_a_slot_without_an_attempt(harness, tmp_path):
    package, settings, _, _ = harness
    folder = tmp_path / "unrun"
    experiment.create_plan(
        [package], folder, settings=settings, jobs_dir=tmp_path / "jobs"
    )
    with pytest.raises(ValueError, match="resume runs slots that never ran"):
        asyncio.run(experiment.replace_attempt(folder, "synthetic-json", 1))


def test_inference_api_failures_are_recorded_and_an_outage_stops_the_job(
    harness, tmp_path, monkeypatch
):
    # A success, then a failure that is recorded while the job goes on, then a
    # second failure in a row, which stops it.
    endings = iter([False, True, True])
    monkeypatch.setattr(experiment, "inference_failure", lambda row, *_: next(endings))
    with pytest.raises(RuntimeError, match="2 attempts in a row"):
        run(harness, tmp_path)
    folder = next((tmp_path / "logs/experiments").iterdir())
    with experiment.journal(folder) as (events, _):
        attempts = [e["attempt"] for e in events if e["event"] == "attempt"]
        reviews = [e for e in events if e["event"] == "review"]
    assert [(r["attempt"], r["disposition"]) for r in reviews] == [
        (attempt, "external_failure") for attempt in attempts[1:]
    ]


@pytest.mark.parametrize(
    ("stop", "last", "blamed"),
    [
        ("model_api_error", {"status": "http_error", "retryable": True}, True),
        ("model_api_error", {"status": "transport_error"}, True),
        ("model_api_error", {"status": "http_error", "retryable": False}, False),
        ("model_api_error", {"status": "settled"}, False),
        ("elapsed_seconds", {"status": "body_error", "retry_wait_seconds": 30}, True),
        ("elapsed_seconds", {"status": "settled"}, False),
    ],
)
def test_only_retryable_api_failures_are_blamed_on_the_api(
    tmp_path, stop, last, blamed
):
    audit = tmp_path / "private/audit.jsonl"
    audit.parent.mkdir()
    audit.write_text(
        json.dumps({"id": "c/0", "stage": "model_request", "call_id": "c", **last})
        + "\n"
    )
    row = {"stop_reason": stop, "path": str(tmp_path / "result.json")}
    assert inference_failure(row) is blamed


def test_the_outage_streak_continues_across_jobs():
    def finished(attempt, blamed):
        review = {
            "event": "review",
            "attempt": attempt,
            "reviewer": "experiment",
            "disposition": "external_failure",
        }
        return [{"event": "result", "attempt": attempt}, *([review] if blamed else [])]

    events = [*finished("a", True), *finished("b", False), *finished("c", True)]
    assert experiment.inference_streak(events) == 1
    events += [{"event": "job_started"}, *finished("d", True)]
    assert experiment.inference_streak(events) == 2
    # The owner's later decision on an attempt replaces the automatic one.
    events.append({"event": "review", "attempt": "c", "reviewer": "human"})
    assert experiment.inference_streak(events) == 1
    # So does a decision to count it, even under the automatic reviewer's name.
    events.append(
        {
            "event": "review",
            "attempt": "d",
            "reviewer": "experiment",
            "disposition": "counted",
        }
    )
    assert experiment.inference_streak(events) == 0


def test_frozen_inputs_are_portable_and_any_change_is_refused(harness, tmp_path):
    folder = run(harness, tmp_path)
    plan = records.read_plan(folder)
    assert "benchmark/draft.toml" in plan["inputs"]["files"]
    assert all(not key.startswith("/") for key in plan["inputs"]["files"])
    assert set(plan["inputs"]["tasks"]) == {job["name"] for job in plan["jobs"]}
    records.verify_inputs(plan)
    plan["inputs"]["files"]["benchmark/draft.toml"] = "0" * 64
    with pytest.raises(ValueError, match="Frozen"):
        records.verify_inputs(plan)
