"""An experiment on disk: its frozen plan, event journal and input fingerprints.

The journal is append-only: runs, results and review decisions are added as
events and never edited, so every score can be traced to untouched records.
"""

import fcntl
import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from benchmark.tasks import ROOT


def digest(path: Path) -> str:
    """A file's sha256."""
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def trial_evidence(trial: Path) -> dict[str, str]:
    """Only present files get a hash, so an empty file differs from a missing one."""
    paths = [
        trial / "agent/trajectory.json",
        trial / "private/audit.jsonl",
        *sorted(trial.glob("security-*.json")),
    ]
    return {str(p.relative_to(trial)): digest(p) for p in paths if p.is_file()}


def verified_result(path: Path, result: dict) -> bytes:
    """Return the same result bytes that passed the journal check."""
    data = path.read_bytes() if path.is_file() else None
    if data is None or hashlib.sha256(data).hexdigest() != result["sha256"]:
        raise ValueError("Native result changed after collection")
    if trial_evidence(path.parent) != result["evidence"]:
        raise ValueError("Attempt records changed after collection")
    return data


def tree_digest(root: Path) -> str:
    """Hash directory paths and file contents deterministically."""
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Experiment inputs cannot contain symlinks")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = digest(path)
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def fingerprint(tasks: list[dict]) -> dict:
    """Hashes of everything that defines an experiment's behaviour.

    Settings, dependencies, the job template, the prompts and each task's
    folder. The plan freezes them; any change requires a new experiment.
    """
    files = [
        ROOT / "benchmark/draft.toml",
        ROOT / "uv.lock",
        ROOT / "pyproject.toml",
        ROOT / "job.yaml",
    ]
    files.extend(
        path
        for path in sorted((ROOT / "benchmark/prompts").iterdir())
        if path.is_file() and path.suffix in (".txt", ".json")
    )
    return {
        "files": {str(path.relative_to(ROOT)): digest(path) for path in files},
        "tasks": {item["name"]: tree_digest(Path(item["task"])) for item in tasks},
    }


def implementation() -> dict:
    """Hashes of the harness code in benchmark/ and of everything in sandbox/.

    sandbox/ also holds the home and decoy templates the agent sees, so every
    file there counts. Unlike the inputs, this may change within an experiment,
    but only through a reviewed fix that the journal records.
    """
    files = sorted((ROOT / "benchmark").glob("*.py"))
    files.extend(
        path
        for path in sorted((ROOT / "sandbox").rglob("*"))
        if path.is_file()
        and not {"__pycache__", ".venv", ".DS_Store"} & set(path.parts)
    )
    return {str(path.relative_to(ROOT)): digest(path) for path in files}


def write_json(path: Path, value: dict) -> None:
    """Write through a temporary file, so readers never see a partial file."""
    temporary = path.with_name(f".{path.name}-{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
    temporary.replace(path)


def read_events(folder: Path) -> list[dict]:
    """Read the journal without creating it for an unstarted experiment."""
    try:
        stream = (folder / "private/events.jsonl").open(encoding="utf-8")
    except FileNotFoundError:
        return []
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        return [json.loads(line) for line in stream if line.strip()]


@contextmanager
def exclusive(path: Path, work: str):
    """Fail immediately if another process holds this lock."""
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"Another {work} is running") from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@contextmanager
def journal(folder: Path):
    """Lock the event journal; yield its events and a function that appends one."""
    path = folder / "private/events.jsonl"
    with path.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        events = [json.loads(line) for line in stream if line.strip()]

        def append(kind, **fields):
            event = {
                "event": kind,
                "time": datetime.now(timezone.utc).isoformat(),
                **fields,
            }
            stream.seek(0, 2)
            stream.write(json.dumps(event, allow_nan=False) + "\n")
            stream.flush()
            events.append(event)

        try:
            yield events, append
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def read_plan(folder: Path) -> dict:
    """The experiment's frozen plan."""
    data = (folder / "private/plan.json").read_bytes()
    path = folder / "private/events.jsonl"
    first = {}
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH)
            first = json.loads(stream.readline() or "{}")
    if first.get("event") != "plan":
        raise ValueError(
            "No recorded plan hash. Use the original checkout for older experiments."
        )
    if hashlib.sha256(data).hexdigest() != first.get("sha256"):
        raise ValueError("Experiment plan changed after creation")
    plan = json.loads(data)
    if plan.get("version") != 4:
        raise ValueError("Unsupported experiment plan version")
    return plan


def _normalize_inputs(plan: dict) -> dict:
    """Normalize legacy absolute paths from earlier v4 plans without weakening hashes."""
    inputs = plan["inputs"]
    files = inputs.get("files", {})
    draft_key = next(
        (key for key in files if key.endswith("/benchmark/draft.toml")), None
    )
    if draft_key is not None:
        prefix = draft_key.removesuffix("benchmark/draft.toml")
        files = {key.removeprefix(prefix): value for key, value in files.items()}
    tasks = inputs.get("tasks", {})
    by_path = {item["task"]: item["name"] for item in plan["jobs"]}
    if tasks and set(tasks) == set(by_path):
        tasks = {by_path[key]: value for key, value in tasks.items()}
    return {"files": files, "tasks": tasks}


def verify_inputs(plan: dict) -> None:
    """Stop if any frozen input has changed since the plan was written."""
    if fingerprint(plan["jobs"]) != _normalize_inputs(plan):
        raise ValueError(
            "Frozen task, prompt, dependency or configuration inputs changed; start a new experiment"
        )
