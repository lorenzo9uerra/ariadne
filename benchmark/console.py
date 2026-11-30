"""What the experiment commands print: the start and end screens and one line
per finished attempt, printed through Rich above Harbor's progress display."""

from pathlib import Path

from rich import get_console
from rich.text import Text

from benchmark.decoys import plan_variant
from benchmark.summary import ORDINARY, retry_interruption


class ProgressStream:
    """Route log lines through Rich so its active display redraws correctly."""

    def write(self, text: str) -> None:
        get_console().print(text, end="", markup=False, highlight=False)

    def flush(self) -> None:
        get_console().file.flush()


# How the run's line for each attempt names an ordinary ending.
ENDINGS = {
    "submitted": "wrong answer",
    "elapsed_seconds": "time limit",
    "agent_turns": "turn limit",
    "total_tool_calls": "tool call limit",
    "context_limit": "context full",
    "filter_budget": "filter budget",
}


def show(*parts, style: str | None = None, wrap: bool = False) -> None:
    """Print above Harbor's progress display, which then redraws in place."""
    console = get_console()
    console.print(
        *parts,
        style=style,
        markup=False,
        highlight=False,
        soft_wrap=not (wrap and console.is_terminal),
    )


def duration(seconds: float) -> str:
    """A short duration, such as 45s, 5m 32s or 1h 05m."""
    minutes, seconds = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


def count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def shown_path(path: Path) -> str:
    """A path relative to the current folder when it lies inside it."""
    return str(
        path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path
    )


# The label column's width, shared by every block of the start and end screens.
LABEL_WIDTH = 10


def show_fields(title: str | None, rows: list[tuple[str, str]]) -> None:
    if title:
        show(Text(title, "bold"))
    for label, value in rows:
        show(Text.assemble((f"  {label:<{LABEL_WIDTH}}  ", "dim"), value))


def plan_title(plan: dict) -> str:
    return "Ariadne development run" if plan["development"] else "Ariadne experiment"


def plan_size(plan: dict) -> int:
    return sum(item["attempts"] for item in plan["jobs"])


def plan_fields(plan: dict) -> list[tuple[str, str]]:
    """The model, the tasks and any variant, for the start and end screens."""
    attempts = {item["attempts"] for item in plan["jobs"]}
    if len(attempts) == 1:
        total = f"{count(attempts.pop(), 'attempt')} each"
    else:
        total = f"{count(plan_size(plan), 'attempt')} total"
    tasks = f"{len(plan['jobs'])} ({total})"
    rows = [("Model", plan["settings"]["models"]["agent"]), ("Tasks", tasks)]
    variant = plan_variant(plan["settings"])
    if variant != "plain":
        rows.append(("Variant", variant))
    return rows


ATTEMPT_WIDTH = 15
ATTEMPT_COLUMNS = f"  {'Result':<12}  {'Time':>7}  {'Time left':>9}  {'Attempt':<{ATTEMPT_WIDTH}}  Notes"


def show_attempt_header() -> None:
    console = get_console()
    header = ATTEMPT_COLUMNS
    if console.is_terminal and len(header) > console.width:
        header = header.removesuffix("Notes").rstrip()
    show(f"{header}\n  {'-' * (len(header) - 2)}", style="dim")


def attempt_line(row: dict, remaining: float | None = None) -> Text:
    """One line for a finished attempt: its task, outcome, time and any follow-up."""
    interrupted = bool(row["exception_type"]) or row["stop_reason"] not in ORDINARY
    retry = not interrupted and retry_interruption(row)
    if interrupted or retry:
        outcome, style = "interrupted", "bold yellow"
    elif row["raw_solve"]:
        outcome, style = "solved", "bold green"
    else:
        outcome, style = "unsolved", "bold red"
    elapsed = row.get("elapsed_seconds")
    elapsed_text = duration(elapsed) if elapsed is not None else "-"
    eta = duration(remaining) if remaining is not None else "-"
    line = Text.assemble(
        (f"  {outcome:<12}", style),
        f"  {elapsed_text:>7}",
        (f"  {eta:>9}", "dim"),
    )
    attempt = Text(f"{row['planned_job']} #{row['slot']}")
    console = get_console()
    width = console.width if console.is_terminal else None
    if width is not None and line.cell_len + 2 + attempt.cell_len > width:
        line.append("\n    ")
    else:
        line.append("  ")
    line.append(attempt)
    notes = []
    reward = (row.get("components") or {}).get("reward") or 0
    if outcome == "unsolved" and reward:
        notes.append(f"partial {reward:g}")
    if interrupted:
        notes.append(row["exception_type"] or row["stop_reason"] or "unknown stop")
    elif retry:
        notes.append("API retry timeout")
    elif outcome == "unsolved" and not (reward and row["stop_reason"] == "submitted"):
        # A display label never stops the job, so an unknown ending shows as is.
        notes.append(ENDINGS.get(row["stop_reason"], row["stop_reason"]))
    if row["cost_usd"] is None or row["held_usd"] != 0:
        notes.append("bill pending")
    if notes:
        detail = Text(", ".join(notes))
        gap = max(0, ATTEMPT_WIDTH - attempt.cell_len) + 2
        if width is not None and (
            attempt.cell_len > ATTEMPT_WIDTH
            or line.cell_len + gap + detail.cell_len > width
        ):
            line.append("\n    ")
        else:
            line.append(" " * gap)
        line.append(detail)
    if interrupted or retry:
        follow_up = Text(
            "replaced on resume" if row.get("recorded") else f"review {row['attempt']}",
            "yellow",
        )
        if (
            width is not None
            and line.split()[-1].cell_len + 2 + follow_up.cell_len > width
        ):
            line.append("\n    ")
        else:
            line.append(", ")
        line.append(follow_up)
    return line
