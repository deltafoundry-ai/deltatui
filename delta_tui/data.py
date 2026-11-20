"""Read-only data layer over a project's ``.claude/`` event streams."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

NOTICE_PREFIX = "<task-notification>"
PHASE_SENTENCE = re.compile(r"This invocation is Phase (\d+)")
TEST_COMMAND = re.compile(r"\bpytest\b")

CLI_EVENTS_NAME = "claude_code_events.jsonl"


@dataclass
class MilestoneWindow:
    index: int
    start: datetime
    end: datetime | None
    status: str
    duration_s: float | None


@dataclass
class MilestoneRollup:
    index: int
    status: str
    duration_s: float | None
    tool_calls: int
    errors: int
    phases: int
    phase1_s: float | None
    phase2_s: float | None
    test_s: float | None
    other_tool_s: float | None
    model_s: float | None


# --------------------------------------------------------------------------
# Readers
# --------------------------------------------------------------------------


def _parse_timestamp(value: object) -> datetime | None:
    """Permissive ISO 8601 parse; ``None`` when absent or unparseable."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def read_jsonl(path: Path) -> list[dict]:
    """Read the JSON objects of a JSONL file; the sole file-open in this module."""
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    records: list[dict] = []
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def resolve_event_sources(
    project_dir: Path, thread: str | None = None
) -> tuple[Path, Path]:
    """Return ``(lifecycle_path, cli_events_path)`` under ``project_dir/.claude``."""
    claude_dir = project_dir / ".claude"
    if not claude_dir.is_dir():
        raise FileNotFoundError(f".claude directory not found: {claude_dir}")
    cli_events_path = claude_dir / CLI_EVENTS_NAME

    if thread is not None:
        lifecycle_path = claude_dir / f"{thread}.jsonl"
        if not lifecycle_path.exists():
            raise FileNotFoundError(f"Lifecycle file not found: {lifecycle_path}")
        return lifecycle_path, cli_events_path

    best: tuple[float, str] | None = None
    best_path: Path | None = None
    for candidate in claude_dir.glob("*.jsonl"):
        if candidate.name == CLI_EVENTS_NAME:
            continue
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue
        key = (mtime, candidate.name)
        if best is None or key > best:
            best = key
            best_path = candidate
    if best_path is None:
        raise FileNotFoundError(f"No lifecycle candidate found in {claude_dir}")
    return best_path, cli_events_path


# --------------------------------------------------------------------------
# Windows
# --------------------------------------------------------------------------


def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]:
    """Pair lifecycle START/END records into non-overlapping windows."""
    windows: list[MilestoneWindow] = []
    open_windows: list[MilestoneWindow] = []

    for record in lifecycle:
        timestamp = _parse_timestamp(record.get("timestamp"))
        index = record.get("milestone_index")
        if timestamp is None or index is None:
            continue
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            for window in open_windows:
                window.end = timestamp
                window.status = "interrupted"
                window.duration_s = None
            open_windows = []
            window = MilestoneWindow(
                index=index, start=timestamp, end=None, status="", duration_s=None
            )
            windows.append(window)
            open_windows.append(window)
        elif event_type == "MILESTONE_END":
            for window in open_windows:
                if window.index == index:
                    window.end = timestamp
                    window.status = record.get("status", "")
                    window.duration_s = record.get("duration_seconds")
                    open_windows.remove(window)
                    break

    windows.sort(key=lambda w: w.start)
    return windows


def prompt_phase(event: dict) -> int | None:
    """The phase number a Foreman prompt names, or ``None``."""
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or prompt.startswith(NOTICE_PREFIX):
        return None
    match = PHASE_SENTENCE.search(prompt)
    if match is None:
        return None
    return int(match.group(1))


# --------------------------------------------------------------------------
# Rollup
# --------------------------------------------------------------------------

_Interval = tuple[datetime, datetime]


def _merge(intervals: list[_Interval]) -> list[_Interval]:
    merged: list[_Interval] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def _length(intervals: list[_Interval]) -> timedelta:
    return sum((end - start for start, end in _merge(intervals)), timedelta(0))


def _is_test_run(event: dict) -> bool:
    if event.get("tool_name") != "Bash":
        return False
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return False
    command = tool_input.get("command")
    return isinstance(command, str) and TEST_COMMAND.search(command) is not None


def _phase_times(
    events: list[tuple[datetime, dict]],
) -> tuple[float | None, float | None, float | None, float | None, float | None]:
    """``(phase1_s, phase2_s, test_s, other_tool_s, model_s)`` for one window."""
    # Latest record of any type per session, and the earliest phase prompt.
    latest: dict[str, datetime] = {}
    phase_prompt: dict[str, tuple[datetime, int]] = {}
    for ts, event in events:
        session = event.get("session_id")
        if not isinstance(session, str):
            continue
        if session not in latest or ts > latest[session]:
            latest[session] = ts
        if event.get("type") == "user_prompt_submit":
            phase = prompt_phase(event)
            if phase is not None:
                current = phase_prompt.get(session)
                if current is None or ts < current[0]:
                    phase_prompt[session] = (ts, phase)

    spans: dict[int, dict[str, _Interval]] = {1: {}, 2: {}}
    for session, (start, phase) in phase_prompt.items():
        if phase in spans:
            spans[phase][session] = (start, latest[session])

    phase1 = _length(list(spans[1].values())) if spans[1] else None
    phase2 = _length(list(spans[2].values())) if spans[2] else None

    phase1_s = phase1.total_seconds() if phase1 is not None else None
    phase2_s = phase2.total_seconds() if phase2 is not None else None
    if phase1 is None:
        return phase1_s, phase2_s, None, None, None

    calls = [
        (ts, event)
        for ts, event in events
        if event.get("type") == "tool_use" and event.get("session_id") in spans[1]
    ]
    if any(not isinstance(event.get("tool_use_id"), str) for _, event in calls):
        return phase1_s, phase2_s, None, None, None

    first_result: dict[str, datetime] = {}
    for ts, event in events:
        if event.get("type") != "tool_result":
            continue
        use_id = event.get("tool_use_id")
        if isinstance(use_id, str) and (
            use_id not in first_result or ts < first_result[use_id]
        ):
            first_result[use_id] = ts

    all_calls: list[_Interval] = []
    test_calls: list[_Interval] = []
    for ts, event in calls:
        span_start, span_end = spans[1][event["session_id"]]
        end = first_result.get(event["tool_use_id"], span_end)
        start = max(ts, span_start)
        end = min(end, span_end)
        if end <= start:
            continue
        all_calls.append((start, end))
        if _is_test_run(event):
            test_calls.append((start, end))

    all_len = _length(all_calls)
    test_len = _length(test_calls)
    return (
        phase1_s,
        phase2_s,
        test_len.total_seconds(),
        (all_len - test_len).total_seconds(),
        (phase1 - all_len).total_seconds(),
    )


def build_rollup(
    lifecycle: list[dict], cli_events: list[dict]
) -> list[MilestoneRollup]:
    """One rollup row per milestone window, in window order."""
    stamped: list[tuple[datetime, dict]] = []
    for event in cli_events:
        if event.get("foreman_session") is False:
            continue
        ts = _parse_timestamp(event.get("timestamp"))
        if ts is None:
            continue
        stamped.append((ts, event))

    rows: list[MilestoneRollup] = []
    for window in milestone_windows(lifecycle):
        events = [
            (ts, event)
            for ts, event in stamped
            if ts >= window.start and (window.end is None or ts <= window.end)
        ]
        tool_calls = sum(1 for _, e in events if e.get("type") == "tool_use")
        errors = sum(
            1
            for _, e in events
            if e.get("type") == "tool_result" and bool(e.get("is_error"))
        )
        phases = {
            p
            for _, e in events
            if e.get("type") == "user_prompt_submit"
            for p in (prompt_phase(e),)
            if p is not None
        }
        phase1_s, phase2_s, test_s, other_tool_s, model_s = _phase_times(events)
        rows.append(
            MilestoneRollup(
                index=window.index,
                status=window.status,
                duration_s=window.duration_s,
                tool_calls=tool_calls,
                errors=errors,
                phases=len(phases),
                phase1_s=phase1_s,
                phase2_s=phase2_s,
                test_s=test_s,
                other_tool_s=other_tool_s,
                model_s=model_s,
            )
        )
    return rows


def load_rollup(project_dir: Path, thread: str | None = None) -> list[MilestoneRollup]:
    """Pull the workflow data: resolve, read and roll up a project's streams."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    lifecycle = read_jsonl(lifecycle_path)
    cli_events = read_jsonl(cli_events_path)
    return build_rollup(lifecycle, cli_events)


# --------------------------------------------------------------------------
# Feed
# --------------------------------------------------------------------------


@dataclass
class FollowEvent:
    kind: str            # "milestone_start"|"milestone_end"|"tool"|"prompt"|"stop"
    ts: datetime
    milestone: int | None
    label: str = ""
    phase: int | None = None
    is_error: bool = False


def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None:
    """Index of the first window in start order with ``start <= ts <= end``."""
    for window in sorted(windows, key=lambda w: w.start):
        if window.start <= ts and (window.end is None or ts <= window.end):
            return window.index
    return None


def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]:
    """Chronological merge of milestone boundaries and the Foreman's CLI events."""
    windows = milestone_windows(lifecycle)

    lifecycle_events: list[FollowEvent] = []
    for record in lifecycle:
        ts = _parse_timestamp(record.get("timestamp"))
        index = record.get("milestone_index")
        if ts is None or index is None:
            continue
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            lifecycle_events.append(FollowEvent(kind="milestone_start", ts=ts, milestone=index))
        elif event_type == "MILESTONE_END":
            lifecycle_events.append(
                FollowEvent(
                    kind="milestone_end",
                    ts=ts,
                    milestone=index,
                    label=record.get("status", ""),
                )
            )

    stamped: list[tuple[datetime, dict]] = []
    for record in cli_events:
        if record.get("foreman_session") is False:
            continue
        ts = _parse_timestamp(record.get("timestamp"))
        if ts is None:
            continue
        stamped.append((ts, record))
    stamped.sort(key=lambda pair: pair[0])  # stable: file order among ties

    cli_feed: list[FollowEvent] = []
    awaiting_stop: set[str] = set()  # sessions whose phase prompt has no stop yet
    for ts, record in stamped:
        kind = record.get("type")
        milestone = attribute_milestone(ts, windows)
        session = record.get("session_id")
        if kind == "tool_use":
            cli_feed.append(
                FollowEvent(
                    kind="tool", ts=ts, milestone=milestone, label=record.get("tool_name", "")
                )
            )
        elif kind == "tool_result":
            if record.get("is_error"):
                cli_feed.append(
                    FollowEvent(
                        kind="tool",
                        ts=ts,
                        milestone=milestone,
                        label=record.get("tool_name", ""),
                        is_error=True,
                    )
                )
        elif kind == "user_prompt_submit":
            phase = prompt_phase(record)
            if phase is None:
                continue
            if isinstance(session, str):
                awaiting_stop.add(session)
            cli_feed.append(
                FollowEvent(kind="prompt", ts=ts, milestone=milestone, phase=phase)
            )
        elif kind == "stop":
            if not isinstance(session, str):
                cli_feed.append(FollowEvent(kind="stop", ts=ts, milestone=milestone))
            elif session in awaiting_stop:
                awaiting_stop.discard(session)
                cli_feed.append(FollowEvent(kind="stop", ts=ts, milestone=milestone))

    merged = lifecycle_events + cli_feed
    merged.sort(key=lambda event: event.ts)
    return merged


def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]:
    """Resolve, read and merge a project's streams into the feed."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    lifecycle = read_jsonl(lifecycle_path)
    cli_events = read_jsonl(cli_events_path)
    return build_feed(lifecycle, cli_events)


# --------------------------------------------------------------------------
# Workspace discovery
# --------------------------------------------------------------------------


@dataclass
class ProjectInfo:
    name: str            # the project subdirectory name
    path: Path           # the project directory
    milestones: int      # number of milestone windows found (0 if none/unreadable)
    latest_status: str   # status of the newest window; "" if open or none
    modified: float      # mtime of the newest .claude/*.jsonl — the sort key


def _newest_stream_mtime(claude_dir: Path) -> float:
    """Newest mtime among ``claude_dir/*.jsonl``; ``0.0`` when none can be read."""
    newest = 0.0
    try:
        for candidate in claude_dir.glob("*.jsonl"):
            try:
                mtime = candidate.stat().st_mtime
            except OSError:
                continue
            if mtime > newest:
                newest = mtime
    except OSError:
        return 0.0
    return newest


def _project_info(path: Path) -> ProjectInfo:
    milestones = 0
    latest_status = ""
    try:
        rollups = load_rollup(path, thread=None)
        milestones = len(rollups)
        latest_status = rollups[-1].status if rollups else ""
    except OSError:
        milestones = 0
        latest_status = ""
    return ProjectInfo(
        name=path.name,
        path=path,
        milestones=milestones,
        latest_status=latest_status,
        modified=_newest_stream_mtime(path / ".claude"),
    )


def list_projects(root: Path) -> list[ProjectInfo]:
    """Discover the builds under ``root``, most recently active first."""
    entries = sorted(root.iterdir())  # an unlistable root raises its OSError
    projects: list[ProjectInfo] = []
    for entry in entries:
        try:
            if not (entry / ".claude").is_dir():
                continue
        except OSError:
            continue
        projects.append(_project_info(entry))
    projects.sort(key=lambda info: (-info.modified, info.name))
    return projects
