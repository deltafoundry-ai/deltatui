"""Read-only data layer over a Directive Loop project's ``.claude/`` event streams.

Two streams are read: the lifecycle stream (``event_type`` records, milestone
starts and ends) and the hook log (``type`` records: tool calls, results,
prompts, stops). Nothing here writes, creates or changes a file.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

NOTICE_PREFIX = "<task-notification>"
PHASE_SENTENCE = re.compile(r"This invocation is Phase (\d+)")
TEST_COMMAND = re.compile(r"\bpytest\b(?![.-])")
STALE_AFTER_S = 600.0

_HOOK_LOG = "claude_code_events.jsonl"
_SPLIT_PHASES = (1, 2)

# One hook-log record with its parsed timestamp.
_Stamped = tuple[datetime, dict]
_Interval = tuple[datetime, datetime]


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
    p1_llm_s: float | None
    p1_test_s: float | None
    p2_llm_s: float | None
    p2_test_s: float | None
    other_s: float | None
    activity: str


@dataclass
class ProjectInfo:
    name: str
    path: Path
    milestones: int
    latest_status: str
    modified: float


@dataclass
class FollowEvent:
    kind: str            # "milestone_start"|"milestone_end"|"tool"|"write"|"prompt"|"stop"
    ts: datetime
    milestone: int | None
    label: str = ""
    phase: int | None = None
    is_error: bool = False


def _parse_timestamp(value: object) -> datetime | None:
    """Parse an ISO 8601 timestamp, keeping its offset; naive means UTC."""
    if not isinstance(value, str):
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def read_jsonl(path: Path) -> list[dict]:
    """Return the JSON objects of ``path``, one per line; ``[]`` if it is missing.

    Lines that are not a JSON object are skipped. Any ``OSError`` other than a
    missing file propagates.
    """
    records: list[dict] = []
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return records
    with handle:
        for line in handle:
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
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
    cli_events_path = claude_dir / _HOOK_LOG

    if thread is not None:
        lifecycle_path = claude_dir / f"{thread}.jsonl"
        if not lifecycle_path.exists():
            raise FileNotFoundError(f"Lifecycle file not found: {lifecycle_path}")
        return lifecycle_path, cli_events_path

    candidates: list[tuple[int, Path]] = []
    for path in claude_dir.glob("*.jsonl"):
        if path.name == _HOOK_LOG:
            continue
        try:
            candidates.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            continue  # a dangling link, or removed since it was listed
    if not candidates:
        raise FileNotFoundError(f"No lifecycle candidate found in {claude_dir}")
    return max(candidates)[1], cli_events_path


def _end_duration(value: object) -> float | None:
    """A ``duration_seconds`` as a float, or ``None`` if it is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value)
    except OverflowError:
        return None


def _lifecycle_key(record: dict) -> tuple[datetime, int] | None:
    """A lifecycle record's time and milestone index; ``None`` if either is bad."""
    at = _parse_timestamp(record.get("timestamp"))
    index = record.get("milestone_index")
    if at is None or not isinstance(index, int) or isinstance(index, bool):
        return None
    return at, index


def _end_status(record: dict) -> str:
    """An end record's ``status``, or ``""`` if it is not a string."""
    status = record.get("status")
    return status if isinstance(status, str) else ""


def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]:
    """Pair milestone starts and ends, in file order; return them sorted by start."""
    windows: list[MilestoneWindow] = []
    # A START ends every open window first, so at most one is ever open.
    open_window: MilestoneWindow | None = None
    for record in lifecycle:
        key = _lifecycle_key(record)
        if key is None:
            continue
        at, index = key
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            if open_window is not None:
                open_window.end = at
                open_window.status = "interrupted"
            open_window = MilestoneWindow(index, at, None, "", None)
            windows.append(open_window)
        elif event_type == "MILESTONE_END":
            if open_window is None or open_window.index != index:
                continue
            open_window.end = at
            open_window.status = _end_status(record)
            open_window.duration_s = _end_duration(record.get("duration_seconds"))
            open_window = None
    return sorted(windows, key=lambda window: window.start)


def prompt_phase(event: dict) -> int | None:
    """The phase number a Foreman prompt names, or ``None``."""
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or prompt.startswith(NOTICE_PREFIX):
        return None
    match = PHASE_SENTENCE.search(prompt)
    return int(match.group(1)) if match else None


def _is_test_run(event: dict) -> bool:
    """Whether a ``tool_use`` record is a Bash call that runs pytest."""
    tool_input = event.get("tool_input")
    if event.get("tool_name") != "Bash" or not isinstance(tool_input, dict):
        return False
    command = tool_input.get("command")
    return isinstance(command, str) and TEST_COMMAND.search(command) is not None


def _union_length(intervals: list[_Interval]) -> timedelta:
    """Total time covered by the intervals; overlaps count once."""
    total = timedelta()
    reached: datetime | None = None
    for begin, end in sorted(intervals):
        if reached is not None and begin < reached:
            begin = reached
        if end > begin:
            total += end - begin
            reached = end
    return total


def _rollup_window(
    window: MilestoneWindow, records: list[_Stamped], now: datetime | None
) -> MilestoneRollup:
    """Roll up one window. ``records`` are its hook records in time order."""
    # The clock applies to the open window only. ``records`` is sorted stably,
    # so its last item is the latest, and the last in the file among equals.
    clock: datetime | None = None
    stale = False
    if now is not None and window.end is None:
        latest = records[-1][0] if records else window.start
        if (now - latest).total_seconds() > STALE_AFTER_S:
            stale = True
        else:
            clock = max(now, latest)

    running_session: str | None = None
    if clock is not None and records and records[-1][1].get("type") != "stop":
        session_id = records[-1][1].get("session_id")
        if isinstance(session_id, str):
            running_session = session_id

    sessions: dict[str, list[_Stamped]] = {}
    answered_at: dict[str, datetime] = {}  # tool_use_id -> its earliest result
    phase_starts: dict[str, tuple[int, datetime]] = {}  # session -> phase, start
    named_phases: set[int] = set()
    for at, event in records:
        kind = event.get("type")
        session_id = event.get("session_id")
        if isinstance(session_id, str):
            sessions.setdefault(session_id, []).append((at, event))
        if kind == "tool_result":
            call_id = event.get("tool_use_id")
            if isinstance(call_id, str):
                answered_at.setdefault(call_id, at)
        elif kind == "user_prompt_submit":
            phase = prompt_phase(event)
            if phase is not None:
                named_phases.add(phase)
                if isinstance(session_id, str):
                    phase_starts.setdefault(session_id, (phase, at))

    tool_calls = 0
    errors = 0
    for at, event in records:
        kind = event.get("type")
        if kind == "tool_result":
            errors += bool(event.get("is_error"))
        elif kind == "tool_use":
            tool_calls += 1
            call_id = event.get("tool_use_id")
            session_id = event.get("session_id")
            if (
                isinstance(call_id, str)
                and call_id not in answered_at
                and isinstance(session_id, str)
                and sessions[session_id][-1][0] > at
            ):
                errors += 1

    phase_s: dict[int, float | None] = dict.fromkeys(_SPLIT_PHASES)
    llm: dict[int, timedelta | None] = dict.fromkeys(_SPLIT_PHASES)
    test: dict[int, timedelta | None] = dict.fromkeys(_SPLIT_PHASES)
    unsplittable = False
    for number in _SPLIT_PHASES:
        spans: list[_Interval] = []
        calls: list[_Interval] = []
        test_runs: list[_Interval] = []
        unpairable = False
        for session_id, (phase, begin) in phase_starts.items():
            if phase != number:
                continue
            own = sessions[session_id]
            end = clock if session_id == running_session else own[-1][0]
            spans.append((begin, end))
            for at, event in own:
                if event.get("type") != "tool_use":
                    continue
                call_id = event.get("tool_use_id")
                if not isinstance(call_id, str):
                    unpairable = True
                    continue
                # The first of these that exists: result, next record, span end.
                finished = answered_at.get(call_id)
                if finished is None:
                    finished = next((later for later, _ in own if later > at), end)
                interval = (max(at, begin), min(finished, end))
                calls.append(interval)
                if _is_test_run(event):
                    test_runs.append(interval)
        if not spans:
            continue
        spanned = _union_length(spans)
        phase_s[number] = spanned.total_seconds()
        if unpairable:
            unsplittable = True
            continue
        llm[number] = spanned - _union_length(calls)
        test[number] = _union_length(test_runs)

    duration_s = window.duration_s
    if clock is not None:
        duration_s = (clock - window.start).total_seconds()

    other_s: float | None = None
    if duration_s is not None and not unsplittable:
        # Summed as timedeltas and converted once, so the parts add up exactly.
        parts = [part for part in (*llm.values(), *test.values()) if part is not None]
        other_s = duration_s - sum(parts, timedelta()).total_seconds()

    activity = ""
    if stale:
        activity = "(stale)"
    elif clock is not None:
        activity = "Other"
        if records:
            last = records[-1][1]
            session_id = last.get("session_id")
            if isinstance(session_id, str) and session_id in phase_starts:
                number = phase_starts[session_id][0]
                kind = last.get("type")
                if number in _SPLIT_PHASES:
                    if kind == "tool_use":
                        if _is_test_run(last):
                            activity = f"P{number} Test"
                    elif kind != "stop":
                        activity = f"P{number} LLM"

    def seconds(value: timedelta | None) -> float | None:
        return None if value is None else value.total_seconds()

    return MilestoneRollup(
        index=window.index,
        status=window.status,
        duration_s=duration_s,
        tool_calls=tool_calls,
        errors=errors,
        phases=len(named_phases),
        phase1_s=phase_s[1],
        phase2_s=phase_s[2],
        p1_llm_s=seconds(llm[1]),
        p1_test_s=seconds(test[1]),
        p2_llm_s=seconds(llm[2]),
        p2_test_s=seconds(test[2]),
        other_s=other_s,
        activity=activity,
    )


def _stamped_records(cli_events: list[dict]) -> list[_Stamped]:
    """The build's hook records in time order, file order among equal times."""
    stamped: list[_Stamped] = []
    for event in cli_events:
        if event.get("foreman_session") is False:
            continue  # another session's activity, not the build's
        at = _parse_timestamp(event.get("timestamp"))
        if at is not None:
            stamped.append((at, event))
    stamped.sort(key=lambda pair: pair[0])
    return stamped


def build_rollup(
    lifecycle: list[dict],
    cli_events: list[dict],
    now: datetime | None = None,
) -> list[MilestoneRollup]:
    """One row per milestone window, in window order.

    ``now`` (timezone-aware) advances the open window only; without it no row
    depends on the clock.
    """
    stamped = _stamped_records(cli_events)
    rows: list[MilestoneRollup] = []
    for window in milestone_windows(lifecycle):
        records = [
            (at, event)
            for at, event in stamped
            if window.start <= at and (window.end is None or at <= window.end)
        ]
        rows.append(_rollup_window(window, records, now))
    return rows


def load_rollup(
    project_dir: Path,
    thread: str | None = None,
    now: datetime | None = None,
) -> list[MilestoneRollup]:
    """Resolve, read and roll up a project's event streams."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    return build_rollup(
        read_jsonl(lifecycle_path), read_jsonl(cli_events_path), now
    )


def _project_info(path: Path) -> ProjectInfo:
    """Summarize one project; an ``OSError`` leaves it at ``0`` / ``""``."""
    mtimes: list[float] = []
    milestones, latest_status = 0, ""
    try:
        unreadable = False
        for stream in (path / ".claude").glob("*.jsonl"):
            try:
                mtimes.append(stream.stat().st_mtime)
            except OSError:
                unreadable = True  # the other streams still date the project
        if not unreadable:
            rollups = load_rollup(path, thread=None)
            if rollups:
                milestones, latest_status = len(rollups), rollups[-1].status
    except OSError:
        pass
    return ProjectInfo(
        path.name, path, milestones, latest_status, max(mtimes, default=0.0)
    )


def list_projects(root: Path) -> list[ProjectInfo]:
    """The projects directly under ``root``, most recently active first.

    A project is a subdirectory holding a ``.claude/``. An ``OSError`` from
    listing ``root`` itself propagates.
    """
    projects: list[ProjectInfo] = []
    for entry in root.iterdir():
        try:
            if not (entry / ".claude").is_dir():
                continue
        except OSError:
            continue
        projects.append(_project_info(entry))
    return sorted(projects, key=lambda info: (-info.modified, info.name))


def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None:
    """The index of the first window, in start order, that contains ``ts``."""
    for window in sorted(windows, key=lambda window: window.start):
        if window.start <= ts and (window.end is None or ts <= window.end):
            return window.index
    return None


def _written_names(record: dict) -> list[str]:
    """The non-empty basenames of a ``tool_use`` record's ``writes`` paths."""
    writes = record.get("writes")
    if not isinstance(writes, list):
        return []
    names = (Path(path).name for path in writes if isinstance(path, str))
    return [name for name in names if name]


def _lifecycle_feed(lifecycle: list[dict]) -> list[FollowEvent]:
    """One event per usable milestone start or end, in file order."""
    events: list[FollowEvent] = []
    for record in lifecycle:
        key = _lifecycle_key(record)
        if key is None:
            continue
        at, index = key
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            events.append(FollowEvent("milestone_start", at, index))
        elif event_type == "MILESTONE_END":
            events.append(
                FollowEvent("milestone_end", at, index, _end_status(record))
            )
    return events


def _cli_feed(
    cli_events: list[dict], windows: list[MilestoneWindow]
) -> list[FollowEvent]:
    """The events the hook log gives, in time order."""
    stamped = _stamped_records(cli_events)

    # tool_use_id -> the label of the write its earliest result emits
    unwritten: dict[str, str] = {}
    for _, record in stamped:
        call_id = record.get("tool_use_id")
        if record.get("type") == "tool_use" and isinstance(call_id, str):
            names = _written_names(record)
            if names:
                unwritten[call_id] = ", ".join(names)

    events: list[FollowEvent] = []
    awaiting_stop: set[str] = set()  # sessions whose phase prompt has no stop yet
    for at, record in stamped:
        kind = record.get("type")
        session_id = record.get("session_id")
        milestone = attribute_milestone(at, windows)
        if kind == "tool_use":
            label = record.get("tool_name", "")
            events.append(FollowEvent("tool", at, milestone, label))
        elif kind == "tool_result":
            if record.get("is_error"):
                label = record.get("tool_name", "")
                events.append(
                    FollowEvent("tool", at, milestone, label, is_error=True)
                )
            call_id = record.get("tool_use_id")
            if isinstance(call_id, str) and call_id in unwritten:
                label = unwritten.pop(call_id)
                events.append(FollowEvent("write", at, milestone, label))
        elif kind == "user_prompt_submit":
            phase = prompt_phase(record)
            if phase is not None:
                events.append(FollowEvent("prompt", at, milestone, phase=phase))
                if isinstance(session_id, str):
                    awaiting_stop.add(session_id)
        elif kind == "stop":
            if isinstance(session_id, str):
                if session_id not in awaiting_stop:
                    continue
                awaiting_stop.remove(session_id)
            events.append(FollowEvent("stop", at, milestone))
    return events


def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]:
    """Both streams as one chronological feed.

    At equal times the milestone events come first; each stream keeps its file
    order.
    """
    events = _lifecycle_feed(lifecycle)
    events += _cli_feed(cli_events, milestone_windows(lifecycle))
    return sorted(events, key=lambda event: event.ts)


def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]:
    """Resolve and read a project's event streams and build their feed."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    return build_feed(read_jsonl(lifecycle_path), read_jsonl(cli_events_path))
