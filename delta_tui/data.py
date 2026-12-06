"""Read-only data layer: Directive Loop event streams -> milestone windows and rollups.

Every function here touches the filesystem only to read it: ``read_jsonl`` opens files for
reading, ``resolve_event_sources`` and ``list_projects`` list and ``stat`` directories.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

NOTICE_PREFIX = "<task-notification>"
PHASE_SENTENCE = re.compile(r"This invocation is Phase (\d+)")
TEST_COMMAND = re.compile(r"\bpytest\b(?![.-])")
STALE_AFTER_S = 600.0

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
    p1_llm_s: float | None
    p1_test_s: float | None
    p2_llm_s: float | None
    p2_test_s: float | None
    other_s: float | None
    activity: str


# --------------------------------------------------------------------------- readers


def read_jsonl(path: Path) -> list[dict]:
    """Read a JSONL file: JSON-object lines only; a missing file is ``[]``."""
    records: list[dict] = []
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict):
                records.append(value)
    return records


def resolve_event_sources(project_dir: Path, thread: str | None = None) -> tuple[Path, Path]:
    """Return ``(lifecycle_path, cli_events_path)`` for a project directory."""
    claude_dir = Path(project_dir) / ".claude"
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
    for entry in claude_dir.iterdir():
        if not entry.name.endswith(".jsonl") or entry.name == CLI_EVENTS_NAME:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        key = (mtime, entry.name)
        if best is None or key > best:
            best, best_path = key, entry
    if best_path is None:
        raise FileNotFoundError(f"No lifecycle candidate found in {claude_dir}")
    return best_path, cli_events_path


# --------------------------------------------------------------------------- windows


def _parse_ts(value: object) -> datetime | None:
    """Permissive timestamp parse: ``Z`` is UTC, offsets are kept, naive is UTC."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]:
    """Pair ``MILESTONE_START`` / ``MILESTONE_END`` records (in file order) into windows."""
    windows: list[MilestoneWindow] = []
    open_window: MilestoneWindow | None = None
    for record in lifecycle:
        if not isinstance(record, dict):
            continue
        ts = _parse_ts(record.get("timestamp"))
        index = record.get("milestone_index")
        if ts is None or not isinstance(index, int) or isinstance(index, bool):
            continue
        kind = record.get("event_type")
        if kind == "MILESTONE_START":
            if open_window is not None:
                open_window.end = ts
                open_window.status = "interrupted"
                open_window.duration_s = None
            open_window = MilestoneWindow(index=index, start=ts, end=None, status="", duration_s=None)
            windows.append(open_window)
        elif kind == "MILESTONE_END":
            if open_window is None or open_window.index != index:
                continue
            open_window.end = ts
            status = record.get("status")
            open_window.status = status if isinstance(status, str) else ""
            duration = record.get("duration_seconds")
            open_window.duration_s = float(duration) if _is_number(duration) else None
            open_window = None
    windows.sort(key=lambda w: w.start)
    return windows


def prompt_phase(event: dict) -> int | None:
    """The Foreman's phase number in a record's ``prompt``, else ``None``."""
    if not isinstance(event, dict):
        return None
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or prompt.startswith(NOTICE_PREFIX):
        return None
    match = PHASE_SENTENCE.search(prompt)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


# --------------------------------------------------------------------------- rollup


def _is_test_run(event: dict) -> bool:
    if event.get("type") != "tool_use" or event.get("tool_name") != "Bash":
        return False
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return False
    command = tool_input.get("command")
    return isinstance(command, str) and TEST_COMMAND.search(command) is not None


def _union(intervals: list[tuple[datetime, datetime]]) -> timedelta:
    """Total length of the union of ``(start, end)`` intervals."""
    total = timedelta(0)
    cur_start: datetime | None = None
    cur_end: datetime | None = None
    for start, end in sorted(intervals, key=lambda iv: (iv[0], iv[1])):
        if end <= start:
            continue
        if cur_end is None or start > cur_end:
            if cur_start is not None and cur_end is not None:
                total += cur_end - cur_start
            cur_start, cur_end = start, end
        elif end > cur_end:
            cur_end = end
    if cur_start is not None and cur_end is not None:
        total += cur_end - cur_start
    return total


def _window_row(
    window: MilestoneWindow,
    events: list[tuple[datetime, dict]],
    now_eff: datetime | None,
) -> MilestoneRollup:
    """One rollup row. ``events`` are the window's CLI events in time order.

    ``now_eff`` is not ``None`` only for a live open window (already clamped).
    """
    live = now_eff is not None

    tool_calls = 0
    errors = 0
    phase_values: set[int] = set()
    first_result: dict[str, datetime] = {}
    session_ts: dict[str, list[datetime]] = {}
    session_phase: dict[str, int] = {}
    session_prompt_ts: dict[str, datetime] = {}

    for ts, event in events:
        kind = event.get("type")
        sid = event.get("session_id")
        if isinstance(sid, str):
            session_ts.setdefault(sid, []).append(ts)
        if kind == "tool_use":
            tool_calls += 1
        elif kind == "tool_result":
            if event.get("is_error"):
                errors += 1
            tid = event.get("tool_use_id")
            if isinstance(tid, str) and tid not in first_result:
                first_result[tid] = ts
        elif kind == "user_prompt_submit":
            phase = prompt_phase(event)
            if phase is not None:
                phase_values.add(phase)
                if isinstance(sid, str) and sid not in session_phase:
                    session_phase[sid] = phase
                    session_prompt_ts[sid] = ts

    for ts, event in events:
        if event.get("type") != "tool_use":
            continue
        tid = event.get("tool_use_id")
        sid = event.get("session_id")
        if not isinstance(tid, str) or tid in first_result or not isinstance(sid, str):
            continue
        if session_ts[sid][-1] > ts:
            errors += 1

    latest_event = events[-1][1] if events else None
    live_sid: str | None = None
    if live and latest_event is not None and latest_event.get("type") != "stop":
        candidate = latest_event.get("session_id")
        if isinstance(candidate, str):
            live_sid = candidate

    # Phase sessions: span, tool intervals.
    spans: dict[int, list[tuple[datetime, datetime]]] = {1: [], 2: []}
    all_calls: dict[int, list[tuple[datetime, datetime]]] = {1: [], 2: []}
    test_calls: dict[int, list[tuple[datetime, datetime]]] = {1: [], 2: []}
    id_missing: dict[int, bool] = {1: False, 2: False}
    for sid, phase in session_phase.items():
        if phase not in spans:
            continue
        span_start = session_prompt_ts[sid]
        span_end = now_eff if sid == live_sid and now_eff is not None else session_ts[sid][-1]
        spans[phase].append((span_start, span_end))
        sts = session_ts[sid]
        for ts, event in events:
            if event.get("type") != "tool_use" or event.get("session_id") != sid:
                continue
            tid = event.get("tool_use_id")
            if not isinstance(tid, str):
                id_missing[phase] = True
                continue
            if tid in first_result:
                end = first_result[tid]
            else:
                pos = bisect_right(sts, ts)
                end = sts[pos] if pos < len(sts) else span_end
            interval = (max(ts, span_start), min(end, span_end))
            all_calls[phase].append(interval)
            if _is_test_run(event):
                test_calls[phase].append(interval)

    phase_s: dict[int, float | None] = {}
    llm_s: dict[int, float | None] = {}
    test_s: dict[int, float | None] = {}
    parts = timedelta(0)
    any_missing_split = False
    for phase in (1, 2):
        if not spans[phase]:
            phase_s[phase] = llm_s[phase] = test_s[phase] = None
            continue
        total_td = _union(spans[phase])
        phase_s[phase] = total_td.total_seconds()
        if id_missing[phase]:
            llm_s[phase] = test_s[phase] = None
            any_missing_split = True
            continue
        test_td = _union(test_calls[phase])
        llm_td = total_td - _union(all_calls[phase])
        llm_s[phase] = llm_td.total_seconds()
        test_s[phase] = test_td.total_seconds()
        parts += llm_td + test_td

    if window.end is not None:
        duration_s = window.duration_s
    elif live and now_eff is not None:
        duration_s = (now_eff - window.start).total_seconds()
    else:
        duration_s = None

    if duration_s is None or any_missing_split:
        other_s = None
    else:
        other_s = duration_s - parts.total_seconds()

    activity = ""
    if live:
        activity = "Other"
        if latest_event is not None and latest_event.get("type") != "stop":
            sid = latest_event.get("session_id")
            phase = session_phase.get(sid) if isinstance(sid, str) else None
            if phase in (1, 2):
                if latest_event.get("type") == "tool_use":
                    if _is_test_run(latest_event):
                        activity = f"P{phase} Test"
                else:
                    activity = f"P{phase} LLM"

    return MilestoneRollup(
        index=window.index,
        status=window.status,
        duration_s=duration_s,
        tool_calls=tool_calls,
        errors=errors,
        phases=len(phase_values),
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
) -> list[MilestoneRollup]:
    """One rollup row per milestone window, in window order."""
    windows = milestone_windows(lifecycle)
    if now is not None and now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    stamped: list[tuple[datetime, dict]] = []
    for event in cli_events:
        if not isinstance(event, dict) or event.get("foreman_session") is False:
            continue
        ts = _parse_ts(event.get("timestamp"))
        if ts is None:
            continue
        stamped.append((ts, event))
    stamped.sort(key=lambda pair: pair[0])  # stable: ties keep file order

    rows: list[MilestoneRollup] = []
    for window in windows:
        events = [
            (ts, event)
            for ts, event in stamped
            if ts >= window.start and (window.end is None or ts <= window.end)
        ]
        now_eff: datetime | None = None
        stale = False
        if window.end is None and now is not None:
            latest_ts = events[-1][0] if events else window.start
            latest_ts = max(latest_ts, window.start)
            if (now - latest_ts).total_seconds() > STALE_AFTER_S:
                stale = True
            else:
                now_eff = max(now, latest_ts)
        row = _window_row(window, events, now_eff)
        if stale:
            row.activity = "(stale)"
        rows.append(row)
    return rows


def load_rollup(
    project_dir: Path,
    thread: str | None = None,
    now: datetime | None = None,
) -> list[MilestoneRollup]:
    """Resolve, read and roll up a project's event streams."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    lifecycle = read_jsonl(lifecycle_path)
    cli_events = read_jsonl(cli_events_path)
    return build_rollup(lifecycle, cli_events, now)


# --------------------------------------------------------------------------- projects


@dataclass
class ProjectInfo:
    name: str
    path: Path
    milestones: int
    latest_status: str
    modified: float


def _newest_mtime(claude_dir: Path) -> float:
    """Newest ``st_mtime`` among ``claude_dir/*.jsonl``; ``0.0`` if none or unreadable."""
    newest = 0.0
    found = False
    try:
        for entry in claude_dir.iterdir():
            if not entry.name.endswith(".jsonl"):
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if not found or mtime > newest:
                newest, found = mtime, True
    except OSError:
        return newest if found else 0.0
    return newest if found else 0.0


def list_projects(root: Path) -> list[ProjectInfo]:
    """One ``ProjectInfo`` per immediate subdirectory of ``root`` holding a ``.claude/``.

    Newest stream first, ties by name. A failure reading one project degrades that project only;
    an ``OSError`` listing ``root`` itself propagates. Never writes.
    """
    root = Path(root)
    children = sorted(root.iterdir(), key=lambda p: p.name)
    projects: list[ProjectInfo] = []
    for child in children:
        claude_dir = child / ".claude"
        try:
            if not child.is_dir() or not claude_dir.is_dir():
                continue
        except OSError:
            continue
        modified = _newest_mtime(claude_dir)
        milestones = 0
        latest_status = ""
        try:
            rollups = load_rollup(child, thread=None)
        except OSError:
            rollups = []
        milestones = len(rollups)
        if rollups:
            latest_status = rollups[-1].status
        projects.append(
            ProjectInfo(
                name=child.name,
                path=child,
                milestones=milestones,
                latest_status=latest_status,
                modified=modified,
            )
        )
    projects.sort(key=lambda info: (-info.modified, info.name))
    return projects


# --------------------------------------------------------------------------- feed


@dataclass
class FollowEvent:
    kind: str  # "milestone_start"|"milestone_end"|"tool"|"write"|"prompt"|"stop"
    ts: datetime
    milestone: int | None
    label: str = ""
    phase: int | None = None
    is_error: bool = False


def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None:
    """Index of the first window (in start order) with ``start <= ts <= end``, else ``None``."""
    for window in sorted(windows, key=lambda w: w.start):
        if window.start <= ts and (window.end is None or ts <= window.end):
            return window.index
    return None


def _tool_label(record: dict) -> str:
    name = record.get("tool_name")
    return name if isinstance(name, str) else ""


def _write_label(record: dict) -> str | None:
    """The ``", "``-joined non-empty basenames of a record's ``str`` ``writes``, else ``None``."""
    writes = record.get("writes")
    if not isinstance(writes, list):
        return None
    names = [Path(p).name for p in writes if isinstance(p, str)]
    names = [n for n in names if n]
    return ", ".join(names) if names else None


def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]:
    """Merge lifecycle and CLI records into one chronological list of ``FollowEvent``."""
    windows = milestone_windows(lifecycle)
    feed: list[FollowEvent] = []

    for record in lifecycle:
        if not isinstance(record, dict):
            continue
        ts = _parse_ts(record.get("timestamp"))
        index = record.get("milestone_index")
        if ts is None or not isinstance(index, int) or isinstance(index, bool):
            continue
        kind = record.get("event_type")
        if kind == "MILESTONE_START":
            feed.append(FollowEvent("milestone_start", ts, index, ""))
        elif kind == "MILESTONE_END":
            status = record.get("status")
            feed.append(
                FollowEvent("milestone_end", ts, index, status if isinstance(status, str) else "")
            )

    stamped: list[tuple[datetime, dict]] = []
    for record in cli_events:
        if not isinstance(record, dict) or record.get("foreman_session") is False:
            continue
        ts = _parse_ts(record.get("timestamp"))
        if ts is None:
            continue
        stamped.append((ts, record))
    stamped.sort(key=lambda pair: pair[0])  # stable: ties keep file order

    write_labels: dict[str, str] = {}
    for _, record in stamped:
        tid = record.get("tool_use_id")
        if record.get("type") != "tool_use" or not isinstance(tid, str) or tid in write_labels:
            continue
        label = _write_label(record)
        if label is not None:
            write_labels[tid] = label

    answered: set[str] = set()
    pending_stop: set[str] = set()
    for ts, record in stamped:
        milestone = attribute_milestone(ts, windows)
        kind = record.get("type")
        if kind == "tool_use":
            feed.append(FollowEvent("tool", ts, milestone, _tool_label(record)))
        elif kind == "tool_result":
            if record.get("is_error"):
                feed.append(FollowEvent("tool", ts, milestone, _tool_label(record), is_error=True))
            tid = record.get("tool_use_id")
            if isinstance(tid, str) and tid in write_labels and tid not in answered:
                answered.add(tid)
                feed.append(FollowEvent("write", ts, milestone, write_labels[tid]))
        elif kind == "user_prompt_submit":
            phase = prompt_phase(record)
            if phase is None:
                continue
            feed.append(FollowEvent("prompt", ts, milestone, phase=phase))
            sid = record.get("session_id")
            if isinstance(sid, str):
                pending_stop.add(sid)
        elif kind == "stop":
            sid = record.get("session_id")
            if sid is None:
                feed.append(FollowEvent("stop", ts, milestone))
            elif isinstance(sid, str) and sid in pending_stop:
                pending_stop.discard(sid)
                feed.append(FollowEvent("stop", ts, milestone))

    feed.sort(key=lambda event: event.ts)  # stable: lifecycle first on ties
    return feed


def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]:
    """Resolve, read and merge a project's event streams into a feed."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread=thread)
    return build_feed(read_jsonl(lifecycle_path), read_jsonl(cli_events_path))
