"""Read-only data layer over a build's event streams and its retrospective."""

import json
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TextIO

NOTICE_PREFIX = "<task-notification>"
PHASE_SENTENCE = re.compile(r"This invocation is Phase (\d+)")
ENTRY_HEADING = re.compile(r"^## Milestone (\d+) - ")
SPEC_GAPS_HEADING = re.compile(r"^### Assumptions & Spec Gaps(?:\s*\([^()]*\))*\s*$")
DECLARATION = re.compile(r"^-\s+\*\*What I did:\*\*")
TEST_COMMAND = re.compile(r"\bpytest\b(?![.-])")
STALE_AFTER_S = 600.0

_CLI_EVENTS_NAME = "claude_code_events.jsonl"

# A CLI record with its parsed timestamp.
_Event = tuple[datetime, dict]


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
    declarations: str = "-"


@dataclass
class ProjectInfo:
    name: str
    path: Path
    milestones: int
    latest_status: str
    modified: float


@dataclass
class FollowEvent:
    """One line of the feed."""

    kind: str  # milestone_start, milestone_end, tool, write, prompt or stop
    ts: datetime
    milestone: int | None
    label: str = ""
    phase: int | None = None
    is_error: bool = False


@dataclass
class _Session:
    """A phase session: the phase it was named for and the span it covers."""

    phase: int
    start: datetime
    end: datetime


def _text_reader(path: Path) -> TextIO:
    """The module's only file access: read-only, never raising on bad bytes."""
    return open(path, "r", encoding="utf-8", errors="replace")


def read_jsonl(path: Path) -> list[dict]:
    """The JSON objects in a JSONL file, one per line; `[]` when it is missing."""
    records: list[dict] = []
    try:
        with _text_reader(path) as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except FileNotFoundError:
        return []
    return records


def resolve_event_sources(
    project_dir: Path, thread: str | None = None
) -> tuple[Path, Path]:
    """Return `(lifecycle_path, cli_events_path)` for a project."""
    claude_dir = project_dir / ".claude"
    if not claude_dir.is_dir():
        raise FileNotFoundError(f".claude directory not found: {claude_dir}")
    cli_events_path = claude_dir / _CLI_EVENTS_NAME

    if thread is not None:
        lifecycle_path = claude_dir / f"{thread}.jsonl"
        if not lifecycle_path.exists():
            raise FileNotFoundError(f"Lifecycle file not found: {lifecycle_path}")
        return lifecycle_path, cli_events_path

    candidates = [p for p in claude_dir.glob("*.jsonl") if p.name != _CLI_EVENTS_NAME]
    if not candidates:
        raise FileNotFoundError(f"No lifecycle candidate found in {claude_dir}")
    return max(candidates, key=lambda p: p.stat().st_mtime), cli_events_path


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def prompt_phase(event: dict) -> int | None:
    """The phase the Foreman's prompt names, or None for any other record."""
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or prompt.startswith(NOTICE_PREFIX):
        return None
    match = PHASE_SENTENCE.search(prompt)
    return int(match.group(1)) if match else None


def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]:
    """Pair lifecycle records, read in file order, into windows sorted by start."""
    windows: list[MilestoneWindow] = []
    # A START ends whatever is open, so at most one window is ever open.
    current: MilestoneWindow | None = None
    for record in lifecycle:
        timestamp = _parse_timestamp(record.get("timestamp"))
        index = record.get("milestone_index")
        # An index that is not an integer counts as missing.
        if timestamp is None or type(index) is not int:
            continue
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            if current is not None:
                current.end = timestamp
                current.status = "interrupted"
            current = MilestoneWindow(index, timestamp, None, "", None)
            windows.append(current)
        elif event_type == "MILESTONE_END":
            if current is None or current.index != index:
                continue
            current.end = timestamp
            status = record.get("status")
            current.status = status if isinstance(status, str) else ""
            current.duration_s = _duration(record.get("duration_seconds"))
            current = None
    return sorted(windows, key=lambda window: window.start)


def _duration(value: object) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value)
    except OverflowError:
        return None


def read_declarations(project_dir: Path) -> dict[int, str]:
    """Declaration counts from the topmost retrospective entry of each milestone."""
    counts: dict[int, str] = {}
    current: int | None = None  # the entry being read, if it is a topmost one
    in_section = False
    try:
        with _text_reader(project_dir / ".ai" / "RETROSPECTIVE.md") as stream:
            for line in stream:
                if line.startswith("## "):
                    current, in_section = None, False
                    heading = ENTRY_HEADING.match(line)
                    if heading and int(heading.group(1)) not in counts:
                        current = int(heading.group(1))
                        counts[current] = "?"
                elif current is None:
                    continue
                elif line.startswith("### "):
                    # Only an entry's first such section is read.
                    in_section = counts[current] == "?" and bool(
                        SPEC_GAPS_HEADING.match(line)
                    )
                    if in_section:
                        counts[current] = "0"
                elif in_section and DECLARATION.match(line):
                    counts[current] = str(int(counts[current]) + 1)
    except OSError:
        return {}
    return counts


def _window_events(window: MilestoneWindow, cli_events: list[dict]) -> list[_Event]:
    """The window's records in time order; equal times keep their file order."""
    events: list[_Event] = []
    for event in cli_events:
        if event.get("foreman_session") is False:
            continue
        timestamp = _parse_timestamp(event.get("timestamp"))
        if timestamp is None or timestamp < window.start:
            continue
        if window.end is not None and timestamp > window.end:
            continue
        events.append((timestamp, event))
    events.sort(key=lambda item: item[0])
    return events


def _session_id(event: dict) -> str | None:
    session_id = event.get("session_id")
    return session_id if isinstance(session_id, str) else None


def _phase_sessions(events: list[_Event]) -> dict[str, _Session]:
    sessions: dict[str, _Session] = {}
    for timestamp, event in events:
        session_id = _session_id(event)
        if session_id is None or session_id in sessions:
            continue
        if event.get("type") != "user_prompt_submit":
            continue
        phase = prompt_phase(event)
        if phase is not None:
            sessions[session_id] = _Session(phase, timestamp, timestamp)
    for timestamp, event in events:
        session = sessions.get(_session_id(event))
        if session is not None:
            session.end = max(session.end, timestamp)
    return sessions


def _first_results(events: list[_Event]) -> dict[str, datetime]:
    """When each answered call got its first result."""
    results: dict[str, datetime] = {}
    for timestamp, event in events:
        call_id = event.get("tool_use_id")
        if event.get("type") == "tool_result" and isinstance(call_id, str):
            results.setdefault(call_id, timestamp)
    return results


def _count_errors(events: list[_Event], results: dict[str, datetime]) -> int:
    latest: dict[str, datetime] = {}
    for timestamp, event in events:
        session_id = _session_id(event)
        if session_id is not None:
            latest[session_id] = timestamp

    errors = 0
    for timestamp, event in events:
        if event.get("type") == "tool_result":
            errors += bool(event.get("is_error"))
        elif event.get("type") == "tool_use":
            call_id = event.get("tool_use_id")
            session_id = _session_id(event)
            if (
                isinstance(call_id, str)
                and call_id not in results
                and session_id is not None
                and latest[session_id] > timestamp
            ):
                errors += 1
    return errors


def _is_test_run(event: dict) -> bool:
    tool_input = event.get("tool_input")
    if event.get("tool_name") != "Bash" or not isinstance(tool_input, dict):
        return False
    command = tool_input.get("command")
    return isinstance(command, str) and TEST_COMMAND.search(command) is not None


def _union(intervals: Iterable[tuple[datetime, datetime]]) -> timedelta:
    """The length covered by the intervals; an empty or inverted one adds nothing."""
    total = timedelta()
    reached: datetime | None = None
    for start, end in sorted(intervals):
        if reached is not None:
            start = max(start, reached)
        if end > start:
            total += end - start
            reached = end
    return total


def _split(
    events: list[_Event],
    results: dict[str, datetime],
    sessions: dict[str, _Session],
) -> tuple[timedelta, timedelta] | None:
    """`(llm, test)` time of one phase's sessions, or None if a call has no id."""
    calls: list[tuple[datetime, datetime]] = []
    tests: list[tuple[datetime, datetime]] = []
    for position, (timestamp, event) in enumerate(events):
        session_id = _session_id(event)
        if event.get("type") != "tool_use" or session_id not in sessions:
            continue
        call_id = event.get("tool_use_id")
        if not isinstance(call_id, str):
            return None
        session = sessions[session_id]
        if call_id in results:
            end = results[call_id]
        else:
            end = next(
                (
                    later
                    for later, other in events[position + 1 :]
                    if later > timestamp and _session_id(other) == session_id
                ),
                session.end,
            )
        interval = (max(timestamp, session.start), min(end, session.end))
        calls.append(interval)
        if _is_test_run(event):
            tests.append(interval)
    spans = [(session.start, session.end) for session in sessions.values()]
    return _union(spans) - _union(calls), _union(tests)


def _activity(events: list[_Event], sessions: dict[str, _Session]) -> str:
    """The name of the cell the open window's latest record is growing."""
    if not events:
        return "Other"
    latest = events[-1][1]
    session = sessions.get(_session_id(latest))
    if session is None or session.phase not in (1, 2) or latest.get("type") == "stop":
        return "Other"
    if latest.get("type") == "tool_use":
        return f"P{session.phase} Test" if _is_test_run(latest) else "Other"
    return f"P{session.phase} LLM"


def _rollup_row(
    window: MilestoneWindow, events: list[_Event], live_end: datetime | None
) -> MilestoneRollup:
    """One window's row; `live_end` is where a running window is measured to."""
    sessions = _phase_sessions(events)
    results = _first_results(events)
    duration_s = window.duration_s
    activity = ""
    if live_end is not None:
        duration_s = (live_end - window.start).total_seconds()
        activity = _activity(events, sessions)
        if events and events[-1][1].get("type") != "stop":
            running = sessions.get(_session_id(events[-1][1]))
            if running is not None:
                running.end = live_end

    phase_s: dict[int, float | None] = {}
    llm_s: dict[int, float | None] = {}
    test_s: dict[int, float | None] = {}
    parts = timedelta()
    split_lost = False
    for phase in (1, 2):
        members = {
            key: session for key, session in sessions.items() if session.phase == phase
        }
        phase_s[phase] = llm_s[phase] = test_s[phase] = None
        if not members:
            continue
        phase_s[phase] = _union(
            (session.start, session.end) for session in members.values()
        ).total_seconds()
        split = _split(events, results, members)
        if split is None:
            split_lost = True
            continue
        llm, test = split
        llm_s[phase] = llm.total_seconds()
        test_s[phase] = test.total_seconds()
        parts += llm + test

    other_s = None
    if duration_s is not None and not split_lost:
        other_s = duration_s - parts.total_seconds()

    named_phases = {
        prompt_phase(event)
        for _, event in events
        if event.get("type") == "user_prompt_submit"
    }
    return MilestoneRollup(
        index=window.index,
        status=window.status,
        duration_s=duration_s,
        tool_calls=sum(event.get("type") == "tool_use" for _, event in events),
        errors=_count_errors(events, results),
        phases=len(named_phases - {None}),
        phase1_s=phase_s[1],
        phase2_s=phase_s[2],
        p1_llm_s=llm_s[1],
        p1_test_s=test_s[1],
        p2_llm_s=llm_s[2],
        p2_test_s=test_s[2],
        other_s=other_s,
        activity=activity,
    )


def build_rollup(
    lifecycle: list[dict],
    cli_events: list[dict],
    now: datetime | None = None,
    declarations: dict[int, str] | None = None,
) -> list[MilestoneRollup]:
    """One row per milestone window; an aware `now` puts the open one on the clock."""
    windows = milestone_windows(lifecycle)
    last_of_index = {window.index: position for position, window in enumerate(windows)}
    rows: list[MilestoneRollup] = []
    for position, window in enumerate(windows):
        events = _window_events(window, cli_events)
        live = window.end is None and now is not None and now.utcoffset() is not None
        if not live:
            row = _rollup_row(window, events, None)
        else:
            latest = max([window.start, *(timestamp for timestamp, _ in events)])
            if (now - latest).total_seconds() > STALE_AFTER_S:
                row = _rollup_row(window, events, None)
                row.activity = "(stale)"
            else:
                row = _rollup_row(window, events, max(now, latest))
        if (
            declarations is not None
            and window.end is not None
            and last_of_index[window.index] == position
        ):
            row.declarations = declarations.get(window.index, "-")
        rows.append(row)
    return rows


def load_rollup(
    project_dir: Path, thread: str | None = None, now: datetime | None = None
) -> list[MilestoneRollup]:
    """Read a project's streams and retrospective and build its rollup."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    return build_rollup(
        read_jsonl(lifecycle_path),
        read_jsonl(cli_events_path),
        now,
        read_declarations(project_dir),
    )


def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None:
    """The index of the first window, in start order, that holds `ts`."""
    for window in sorted(windows, key=lambda window: window.start):
        if window.start <= ts and (window.end is None or ts <= window.end):
            return window.index
    return None


def _lifecycle_feed(lifecycle: list[dict]) -> list[FollowEvent]:
    """The milestone starts and ends, in file order."""
    feed: list[FollowEvent] = []
    for record in lifecycle:
        timestamp = _parse_timestamp(record.get("timestamp"))
        index = record.get("milestone_index")
        if timestamp is None or type(index) is not int:
            continue
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            feed.append(FollowEvent("milestone_start", timestamp, index))
        elif event_type == "MILESTONE_END":
            status = record.get("status")
            label = status if isinstance(status, str) else ""
            feed.append(FollowEvent("milestone_end", timestamp, index, label))
    return feed


def _tool_label(record: dict) -> str:
    name = record.get("tool_name")
    return name if isinstance(name, str) else ""


def _written_names(record: dict) -> str:
    """The basenames of the files a call writes, comma-joined; `""` for none."""
    writes = record.get("writes")
    if not isinstance(writes, list):
        return ""
    names = (Path(path).name for path in writes if isinstance(path, str))
    return ", ".join(name for name in names if name)


def _cli_feed(
    cli_events: list[dict], windows: list[MilestoneWindow]
) -> list[FollowEvent]:
    """The hook records' events, in time order; equal times keep their file order."""
    events: list[_Event] = []
    for record in cli_events:
        if record.get("foreman_session") is False:
            continue
        timestamp = _parse_timestamp(record.get("timestamp"))
        if timestamp is not None:
            events.append((timestamp, record))
    events.sort(key=lambda item: item[0])

    # What each writing call will name once a result answers it.
    writes: dict[str, str] = {}
    for _, record in events:
        call_id = record.get("tool_use_id")
        if record.get("type") == "tool_use" and isinstance(call_id, str):
            names = _written_names(record)
            if names:
                writes[call_id] = names

    feed: list[FollowEvent] = []
    owed_a_stop: list[object] = []  # sessions with a phase prompt not yet stopped
    for timestamp, record in events:
        milestone = attribute_milestone(timestamp, windows)
        kind = record.get("type")
        if kind == "tool_use":
            label = _tool_label(record)
            feed.append(FollowEvent("tool", timestamp, milestone, label))
        elif kind == "tool_result":
            if record.get("is_error"):
                label = _tool_label(record)
                feed.append(
                    FollowEvent("tool", timestamp, milestone, label, is_error=True)
                )
            call_id = record.get("tool_use_id")
            # Popped, so that only the first result of a call writes.
            if isinstance(call_id, str) and call_id in writes:
                label = writes.pop(call_id)
                feed.append(FollowEvent("write", timestamp, milestone, label))
        elif kind == "user_prompt_submit":
            phase = prompt_phase(record)
            if phase is None:
                continue
            feed.append(FollowEvent("prompt", timestamp, milestone, phase=phase))
            session_id = record.get("session_id")
            if session_id is not None and session_id not in owed_a_stop:
                owed_a_stop.append(session_id)
        elif kind == "stop":
            session_id = record.get("session_id")
            if session_id is not None:
                if session_id not in owed_a_stop:
                    continue
                owed_a_stop.remove(session_id)
            feed.append(FollowEvent("stop", timestamp, milestone))
    return feed


def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]:
    """Both streams as one chronological log of what happened."""
    windows = milestone_windows(lifecycle)
    feed = _lifecycle_feed(lifecycle) + _cli_feed(cli_events, windows)
    # Stable: at equal times milestone records come first.
    return sorted(feed, key=lambda event: event.ts)


def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]:
    """Read a project's streams and build its feed."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    return build_feed(read_jsonl(lifecycle_path), read_jsonl(cli_events_path))


def _newest_stream_mtime(claude_dir: Path) -> float:
    """The newest mtime among the `*.jsonl` files; `0.0` when there is none."""
    infos = [path.stat() for path in claude_dir.glob("*.jsonl")]
    return max(
        (info.st_mtime for info in infos if stat.S_ISREG(info.st_mode)), default=0.0
    )


def list_projects(root: Path) -> list[ProjectInfo]:
    """The projects directly under `root`, most recently active first.

    Raises `OSError` only when `root` itself cannot be listed.
    """
    projects: list[ProjectInfo] = []
    for path in root.iterdir():
        claude_dir = path / ".claude"
        try:
            # Fails for a plain file and for a directory without a `.claude`.
            if not stat.S_ISDIR(claude_dir.stat().st_mode):
                continue
        except OSError:
            continue
        modified = 0.0
        rollups: list[MilestoneRollup] = []
        try:
            modified = _newest_stream_mtime(claude_dir)
            rollups = load_rollup(path, thread=None)
        except OSError:
            pass
        projects.append(
            ProjectInfo(
                name=path.name,
                path=path,
                milestones=len(rollups),
                latest_status=rollups[-1].status if rollups else "",
                modified=modified,
            )
        )
    return sorted(
        projects,
        key=lambda info: (info.modified == 0.0, -info.modified, info.name),
    )
