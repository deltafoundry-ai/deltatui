"""Read-only data layer over a project's `.claude/` event streams."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

CLI_EVENTS_NAME = "claude_code_events.jsonl"


@dataclass
class MilestoneWindow:
    index: int
    start: datetime
    end: datetime | None
    status: str
    duration_s: float | None


@dataclass
class ProjectInfo:
    name: str
    path: Path
    milestones: int
    latest_status: str
    modified: float


@dataclass
class MilestoneRollup:
    index: int
    status: str
    duration_s: float | None
    tool_calls: int
    errors: int
    phases: int


@dataclass
class FollowEvent:
    kind: str  # "milestone_start"|"milestone_end"|"tool"|"prompt"|"stop"
    ts: datetime
    milestone: int | None
    label: str = ""
    phase: int | None = None
    is_error: bool = False


def _parse_timestamp(value: object) -> datetime | None:
    """Permissive ISO 8601: trailing Z is UTC, naive is UTC, failure is None."""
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
    """Read JSON objects from a JSONL file; missing file is `[]`, other OSError propagates."""
    records: list[dict] = []
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return records
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    return records


def resolve_event_sources(project_dir: Path, thread: str | None = None) -> tuple[Path, Path]:
    """Return `(lifecycle_path, cli_events_path)` under `project_dir / ".claude"`."""
    claude_dir = project_dir / ".claude"
    if not claude_dir.is_dir():
        raise FileNotFoundError(f".claude directory not found: {claude_dir}")
    cli_events_path = claude_dir / CLI_EVENTS_NAME
    if thread is not None:
        lifecycle_path = claude_dir / f"{thread}.jsonl"
        if not lifecycle_path.exists():
            raise FileNotFoundError(f"Lifecycle file not found: {lifecycle_path}")
        return lifecycle_path, cli_events_path
    candidates = [p for p in claude_dir.glob("*.jsonl") if p.name != CLI_EVENTS_NAME]
    if not candidates:
        raise FileNotFoundError(f"No lifecycle candidate found in {claude_dir}")
    lifecycle_path = max(candidates, key=lambda p: (p.stat().st_mtime, p.name))
    return lifecycle_path, cli_events_path


def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]:
    """Pair lifecycle START/END records into non-overlapping windows."""
    windows: list[MilestoneWindow] = []
    open_windows: list[MilestoneWindow] = []
    for record in lifecycle:
        ts = _parse_timestamp(record.get("timestamp"))
        index = record.get("milestone_index")
        if ts is None or isinstance(index, bool) or not isinstance(index, int):
            continue
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            for window in open_windows:
                window.end = ts
                window.status = "interrupted"
                window.duration_s = None
            open_windows = []
            window = MilestoneWindow(index=index, start=ts, end=None, status="", duration_s=None)
            windows.append(window)
            open_windows.append(window)
        elif event_type == "MILESTONE_END":
            match = next((w for w in open_windows if w.index == index), None)
            if match is None:
                continue
            open_windows.remove(match)
            match.end = ts
            status = record.get("status")
            match.status = status if isinstance(status, str) else ""
            duration = record.get("duration_seconds")
            if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                match.duration_s = float(duration)
            else:
                match.duration_s = None
    return sorted(windows, key=lambda w: w.start)


def build_rollup(lifecycle: list[dict], cli_events: list[dict]) -> list[MilestoneRollup]:
    """One rollup row per lifecycle window, counting CLI events inside it."""
    windows = milestone_windows(lifecycle)
    timed: list[tuple[datetime, dict]] = []
    for event in cli_events:
        ts = _parse_timestamp(event.get("timestamp"))
        if ts is not None:
            timed.append((ts, event))
    rows: list[MilestoneRollup] = []
    for window in windows:
        tool_calls = errors = phases = 0
        for ts, event in timed:
            if ts < window.start or (window.end is not None and ts > window.end):
                continue
            kind = event.get("type")
            if kind == "tool_use":
                tool_calls += 1
            elif kind == "tool_result" and event.get("is_error"):
                errors += 1
            elif kind == "user_prompt_submit":
                phases += 1
        rows.append(
            MilestoneRollup(
                index=window.index,
                status=window.status,
                duration_s=window.duration_s,
                tool_calls=tool_calls,
                errors=errors,
                phases=phases,
            )
        )
    return rows


def load_rollup(project_dir: Path, thread: str | None = None) -> list[MilestoneRollup]:
    """Single entry point: resolve, read both streams, and build the rollup."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    lifecycle_records = read_jsonl(lifecycle_path)
    cli_events_records = read_jsonl(cli_events_path)
    return build_rollup(lifecycle_records, cli_events_records)


def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None:
    """Index of the first window (in the given start order) containing `ts`, else None."""
    for window in windows:
        if window.start <= ts and (window.end is None or ts <= window.end):
            return window.index
    return None


def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]:
    """Chronological feed of lifecycle and hook events, hooks attributed to windows."""
    windows = milestone_windows(lifecycle)
    events: list[FollowEvent] = []
    for record in lifecycle:
        ts = _parse_timestamp(record.get("timestamp"))
        index = record.get("milestone_index")
        if ts is None or isinstance(index, bool) or not isinstance(index, int):
            continue
        event_type = record.get("event_type")
        if event_type == "MILESTONE_START":
            events.append(FollowEvent(kind="milestone_start", ts=ts, milestone=index, label=""))
        elif event_type == "MILESTONE_END":
            status = record.get("status", "")
            events.append(
                FollowEvent(
                    kind="milestone_end",
                    ts=ts,
                    milestone=index,
                    label=status if isinstance(status, str) else "",
                )
            )
    timed: list[tuple[datetime, dict]] = []
    for record in cli_events:
        ts = _parse_timestamp(record.get("timestamp"))
        if ts is not None:
            timed.append((ts, record))
    timed.sort(key=lambda pair: pair[0])  # prompt ordinals follow time, not file order
    prompt_counts: dict[int | None, int] = {}
    for ts, record in timed:
        milestone = attribute_milestone(ts, windows)
        kind = record.get("type")
        tool_name = record.get("tool_name", "")
        label = tool_name if isinstance(tool_name, str) else ""
        if kind == "tool_use":
            events.append(FollowEvent(kind="tool", ts=ts, milestone=milestone, label=label))
        elif kind == "tool_result":
            if record.get("is_error"):
                events.append(
                    FollowEvent(kind="tool", ts=ts, milestone=milestone, label=label, is_error=True)
                )
        elif kind == "user_prompt_submit":
            prompt_counts[milestone] = prompt_counts.get(milestone, 0) + 1
            events.append(
                FollowEvent(
                    kind="prompt",
                    ts=ts,
                    milestone=milestone,
                    phase=min(prompt_counts[milestone], 3),
                )
            )
        elif kind == "stop":
            events.append(FollowEvent(kind="stop", ts=ts, milestone=milestone))
    events.sort(key=lambda event: event.ts)
    return events


def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]:
    """Single entry point: resolve, read both streams, and build the feed."""
    lifecycle_path, cli_events_path = resolve_event_sources(project_dir, thread)
    lifecycle_records = read_jsonl(lifecycle_path)
    cli_events_records = read_jsonl(cli_events_path)
    return build_feed(lifecycle_records, cli_events_records)


def _project_info(path: Path) -> ProjectInfo:
    """Read one project; any OSError degrades it to zero milestones."""
    milestones = 0
    latest_status = ""
    modified = 0.0
    try:
        streams = list((path / ".claude").glob("*.jsonl"))
        if streams:
            modified = max(p.stat().st_mtime for p in streams)
        rows = load_rollup(path, thread=None)
        milestones = len(rows)
        latest_status = rows[-1].status if rows else ""
    except OSError:
        milestones = 0
        latest_status = ""
    return ProjectInfo(
        name=path.name,
        path=path,
        milestones=milestones,
        latest_status=latest_status,
        modified=modified,
    )


def list_projects(root: Path) -> list[ProjectInfo]:
    """Discover `root`'s immediate subdirectories holding `.claude/`, newest activity first."""
    projects: list[ProjectInfo] = []
    for entry in root.iterdir():
        try:
            if not (entry / ".claude").is_dir():
                continue
        except OSError:
            continue
        projects.append(_project_info(entry))
    projects.sort(key=lambda info: (-info.modified, info.name))
    return projects
