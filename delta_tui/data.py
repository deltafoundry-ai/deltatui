"""Read-only data layer: parses `.claude/` event streams into rollup models."""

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


@dataclass
class ProjectInfo:
    name: str
    path: Path
    milestones: int
    latest_status: str
    modified: float


def _parse_ts(value: object) -> datetime | None:
    """Parse a timestamp permissively; None when absent or unparseable."""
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
    """Read JSON-object lines from `path`; [] when it does not exist."""
    records: list[dict] = []
    try:
        handle = open(path, "r", encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    with handle:
        for line in handle:
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                records.append(value)
    return records


def resolve_event_sources(
    project_dir: Path, thread: str | None = None
) -> tuple[Path, Path]:
    """Return (lifecycle_path, cli_events_path) under project_dir/.claude."""
    claude_dir = project_dir / ".claude"
    if not claude_dir.is_dir():
        raise FileNotFoundError(f".claude directory not found: {claude_dir}")
    cli_path = claude_dir / CLI_EVENTS_NAME
    if thread is not None:
        lifecycle = claude_dir / f"{thread}.jsonl"
        if not lifecycle.exists():
            raise FileNotFoundError(f"Lifecycle file not found: {lifecycle}")
        return lifecycle, cli_path
    candidates = [p for p in claude_dir.glob("*.jsonl") if p.name != CLI_EVENTS_NAME]
    if not candidates:
        raise FileNotFoundError(f"No lifecycle candidate found in {claude_dir}")
    newest = max(candidates, key=lambda p: (p.stat().st_mtime, p.name))
    return newest, cli_path


def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]:
    """Pair MILESTONE_START/END records, in file order, into windows."""
    windows: list[MilestoneWindow] = []
    open_windows: list[MilestoneWindow] = []
    for record in lifecycle:
        ts = _parse_ts(record.get("timestamp"))
        index = record.get("milestone_index")
        if ts is None or index is None:
            continue
        kind = record.get("event_type")
        if kind == "MILESTONE_START":
            for window in open_windows:
                window.status = "interrupted"
                window.duration_s = None
                window.end = ts
            open_windows = []
            window = MilestoneWindow(
                index=index, start=ts, end=None, status="", duration_s=None
            )
            windows.append(window)
            open_windows.append(window)
        elif kind == "MILESTONE_END":
            for window in open_windows:
                if window.index == index:
                    window.end = ts
                    window.status = record.get("status")
                    window.duration_s = record.get("duration_seconds")
                    open_windows.remove(window)
                    break
    return sorted(windows, key=lambda w: w.start)


def build_rollup(
    lifecycle: list[dict], cli_events: list[dict]
) -> list[MilestoneRollup]:
    """One rollup row per milestone window, with CLI event counts."""
    events: list[tuple[datetime, dict]] = []
    for event in cli_events:
        if event.get("foreman_session") is False:
            continue
        ts = _parse_ts(event.get("timestamp"))
        if ts is None:
            continue
        events.append((ts, event))

    rows: list[MilestoneRollup] = []
    for window in milestone_windows(lifecycle):
        tool_calls = errors = phases = 0
        for ts, event in events:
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
    """Resolve, read and roll up a project's event streams."""
    lifecycle_path, cli_path = resolve_event_sources(project_dir, thread)
    return build_rollup(read_jsonl(lifecycle_path), read_jsonl(cli_path))


def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None:
    """Index of the first window, in start order, containing `ts`; else None."""
    for window in windows:
        if window.start <= ts and (window.end is None or ts <= window.end):
            return window.index
    return None


def _tool_label(record: dict) -> str:
    name = record.get("tool_name")
    return name if isinstance(name, str) else ""


def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]:
    """Merge lifecycle and CLI records into one chronological feed."""
    windows = milestone_windows(lifecycle)
    feed: list[FollowEvent] = []

    for record in lifecycle:
        ts = _parse_ts(record.get("timestamp"))
        index = record.get("milestone_index")
        if ts is None or index is None:
            continue
        kind = record.get("event_type")
        if kind == "MILESTONE_START":
            feed.append(FollowEvent(kind="milestone_start", ts=ts, milestone=index))
        elif kind == "MILESTONE_END":
            status = record.get("status")
            feed.append(
                FollowEvent(
                    kind="milestone_end",
                    ts=ts,
                    milestone=index,
                    label=status if isinstance(status, str) else "",
                )
            )

    timed: list[tuple[datetime, dict]] = []
    for event in cli_events:
        if event.get("foreman_session") is False:
            continue
        ts = _parse_ts(event.get("timestamp"))
        if ts is None:
            continue
        timed.append((ts, event))
    # Prompt ordinals follow time, not file order.
    timed.sort(key=lambda pair: pair[0])

    prompt_counts: dict[int | None, int] = {}
    for ts, event in timed:
        milestone = attribute_milestone(ts, windows)
        kind = event.get("type")
        if kind == "tool_use":
            feed.append(
                FollowEvent(
                    kind="tool", ts=ts, milestone=milestone, label=_tool_label(event)
                )
            )
        elif kind == "tool_result":
            if event.get("is_error"):
                feed.append(
                    FollowEvent(
                        kind="tool",
                        ts=ts,
                        milestone=milestone,
                        label=_tool_label(event),
                        is_error=True,
                    )
                )
        elif kind == "user_prompt_submit":
            ordinal = prompt_counts.get(milestone, 0) + 1
            prompt_counts[milestone] = ordinal
            feed.append(
                FollowEvent(
                    kind="prompt", ts=ts, milestone=milestone, phase=min(ordinal, 3)
                )
            )
        elif kind == "stop":
            feed.append(FollowEvent(kind="stop", ts=ts, milestone=milestone))

    feed.sort(key=lambda e: e.ts)
    return feed


def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]:
    """Resolve, read and merge a project's event streams into a feed."""
    lifecycle_path, cli_path = resolve_event_sources(project_dir, thread)
    return build_feed(read_jsonl(lifecycle_path), read_jsonl(cli_path))


def _newest_stream_mtime(claude_dir: Path) -> float:
    """mtime of the newest `*.jsonl` file under `claude_dir`; 0.0 when none."""
    newest = 0.0
    try:
        candidates = list(claude_dir.glob("*.jsonl"))
    except OSError:
        return 0.0
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            mtime = float(candidate.stat().st_mtime)
        except OSError:
            continue
        if mtime > newest:
            newest = mtime
    return newest


def list_projects(root: Path) -> list[ProjectInfo]:
    """Discover build workspaces (subdirectories holding `.claude/`) under root.

    Newest-active first, ties by name. Raises the OSError of listing `root`.
    """
    children = sorted(root.iterdir(), key=lambda p: p.name)
    projects: list[ProjectInfo] = []
    for child in children:
        try:
            if not (child.is_dir() and (child / ".claude").is_dir()):
                continue
        except OSError:
            continue
        milestones = 0
        latest_status = ""
        try:
            rows = load_rollup(child, thread=None)
            milestones = len(rows)
            if rows:
                latest_status = rows[-1].status or ""
        except OSError:
            milestones = 0
            latest_status = ""
        projects.append(
            ProjectInfo(
                name=child.name,
                path=child,
                milestones=milestones,
                latest_status=latest_status,
                modified=_newest_stream_mtime(child / ".claude"),
            )
        )
    projects.sort(key=lambda info: (-info.modified, info.name))
    return projects
