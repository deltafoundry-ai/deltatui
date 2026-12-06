"""Read-only data layer: parse a project's ``.claude/`` event streams into rollups.

Nothing in this module writes, creates, deletes or mutates a file. The sole
file-open is :func:`read_jsonl`, which opens read-only.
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

_CLI_EVENTS_NAME = "claude_code_events.jsonl"


@dataclass(frozen=True)
class MilestoneWindow:
    index: int
    start: datetime
    end: datetime | None
    status: str
    duration_s: float | None


@dataclass(frozen=True)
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


# --------------------------------------------------------------------------
# Readers
# --------------------------------------------------------------------------


def read_jsonl(path: Path) -> list[dict]:
    """Read a JSONL file into a list of objects; the module's sole file-open."""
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


def resolve_event_sources(
    project_dir: Path, thread: str | None = None
) -> tuple[Path, Path]:
    """Return ``(lifecycle_path, cli_events_path)`` under ``project_dir/.claude``."""
    claude_dir = project_dir / ".claude"
    if not claude_dir.is_dir():
        raise FileNotFoundError(f".claude directory not found: {claude_dir}")
    cli_path = claude_dir / _CLI_EVENTS_NAME
    if thread is not None:
        lifecycle_path = claude_dir / f"{thread}.jsonl"
        if not lifecycle_path.exists():
            raise FileNotFoundError(f"Lifecycle file not found: {lifecycle_path}")
        return lifecycle_path, cli_path

    best: Path | None = None
    best_key: tuple[int, str] | None = None
    for candidate in claude_dir.glob("*.jsonl"):
        if candidate.name == _CLI_EVENTS_NAME:
            continue
        try:
            mtime = candidate.stat().st_mtime_ns
        except OSError:
            continue
        key = (mtime, candidate.name)
        if best_key is None or key > best_key:
            best, best_key = candidate, key
    if best is None:
        raise FileNotFoundError(f"No lifecycle candidate found in {claude_dir}")
    return best, cli_path


# --------------------------------------------------------------------------
# Timestamps and windows
# --------------------------------------------------------------------------


def _parse_ts(value: object) -> datetime | None:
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


def _duration_value(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value)
    except (OverflowError, ValueError):
        return None


def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]:
    """Pair ``MILESTONE_START`` / ``MILESTONE_END`` records into windows."""
    done: list[MilestoneWindow] = []
    open_windows: list[MilestoneWindow] = []

    for record in lifecycle:
        kind = record.get("event_type")
        if kind not in ("MILESTONE_START", "MILESTONE_END"):
            continue
        index = record.get("milestone_index")
        ts = _parse_ts(record.get("timestamp"))
        if index is None or ts is None:
            continue
        if kind == "MILESTONE_START":
            for win in open_windows:
                done.append(
                    MilestoneWindow(win.index, win.start, ts, "interrupted", None)
                )
            open_windows = [MilestoneWindow(index, ts, None, "", None)]
        else:
            for pos, win in enumerate(open_windows):
                if win.index == index:
                    status = record.get("status")
                    done.append(
                        MilestoneWindow(
                            win.index,
                            win.start,
                            ts,
                            status if isinstance(status, str) else "",
                            _duration_value(record.get("duration_seconds")),
                        )
                    )
                    del open_windows[pos]
                    break

    done.extend(open_windows)
    done.sort(key=lambda w: w.start)
    return done


def prompt_phase(event: dict) -> int | None:
    """Phase number named by the Foreman's sentence in ``prompt``, else ``None``."""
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


@dataclass(frozen=True)
class _Rec:
    ts: datetime
    event: dict

    @property
    def type(self) -> object:
        return self.event.get("type")

    @property
    def session(self) -> str | None:
        sid = self.event.get("session_id")
        return sid if isinstance(sid, str) else None


def _is_test_run(event: dict) -> bool:
    if event.get("type") != "tool_use" or event.get("tool_name") != "Bash":
        return False
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return False
    command = tool_input.get("command")
    return isinstance(command, str) and TEST_COMMAND.search(command) is not None


def _union(intervals: list[tuple[datetime, datetime]]) -> timedelta:
    total = timedelta(0)
    current_start: datetime | None = None
    current_end: datetime | None = None
    for lo, hi in sorted(intervals, key=lambda iv: iv[0]):
        if hi < lo:
            continue
        if current_end is None or lo > current_end:
            if current_start is not None and current_end is not None:
                total += current_end - current_start
            current_start, current_end = lo, hi
        elif hi > current_end:
            current_end = hi
    if current_start is not None and current_end is not None:
        total += current_end - current_start
    return total


def _rollup_row(
    window: MilestoneWindow,
    recs: list[_Rec],
    duration_s: float | None,
    grow: tuple[str, datetime] | None,
    activity_on: bool,
) -> MilestoneRollup:
    """One row from the window's records (already sorted by time, file order)."""
    tool_calls = 0
    phase_values: set[int] = set()
    answered: dict[str, int] = {}
    next_in_session: list[int | None] = [None] * len(recs)
    last_seen: dict[str, int] = {}
    last_pos: dict[str, int] = {}
    # Phase session: sid -> (phase, prompt ts), from its earliest phase prompt.
    sessions: dict[str, tuple[int, datetime]] = {}

    for pos, rec in enumerate(recs):
        rtype = rec.type
        sid = rec.session
        if sid is not None:
            if sid in last_seen:
                next_in_session[last_seen[sid]] = pos
            last_seen[sid] = pos
            last_pos[sid] = pos
        if rtype == "tool_use":
            tool_calls += 1
        elif rtype == "tool_result":
            tid = rec.event.get("tool_use_id")
            if isinstance(tid, str):
                answered.setdefault(tid, pos)
        elif rtype == "user_prompt_submit":
            phase = prompt_phase(rec.event)
            if phase is not None:
                phase_values.add(phase)
                if sid is not None and sid not in sessions:
                    sessions[sid] = (phase, rec.ts)

    errors = 0
    for pos, rec in enumerate(recs):
        if rec.type == "tool_result" and rec.event.get("is_error"):
            errors += 1
        elif rec.type == "tool_use":
            tid = rec.event.get("tool_use_id")
            if (
                isinstance(tid, str)
                and tid not in answered
                and next_in_session[pos] is not None
            ):
                errors += 1

    # Spans of phase 1 and 2 sessions.
    spans: dict[str, tuple[datetime, datetime]] = {}
    for sid, (phase, start_ts) in sessions.items():
        if phase not in (1, 2):
            continue
        end_ts = recs[last_pos[sid]].ts
        if grow is not None and grow[0] == sid:
            end_ts = max(end_ts, grow[1])
        spans[sid] = (start_ts, max(start_ts, end_ts))

    phase_td: dict[int, timedelta | None] = {}
    llm_td: dict[int, timedelta | None] = {}
    test_td: dict[int, timedelta | None] = {}
    for phase in (1, 2):
        sids = [sid for sid in spans if sessions[sid][0] == phase]
        if not sids:
            phase_td[phase] = llm_td[phase] = test_td[phase] = None
            continue
        phase_len = _union([spans[sid] for sid in sids])
        phase_td[phase] = phase_len
        tool_ivs: list[tuple[datetime, datetime]] = []
        test_ivs: list[tuple[datetime, datetime]] = []
        valid = True
        for pos, rec in enumerate(recs):
            if rec.type != "tool_use" or rec.session not in sids:
                continue
            tid = rec.event.get("tool_use_id")
            if not isinstance(tid, str):
                valid = False
                break
            span_lo, span_hi = spans[rec.session]
            if tid in answered:
                end_ts = recs[answered[tid]].ts
            elif next_in_session[pos] is not None:
                end_ts = recs[next_in_session[pos]].ts
            else:
                end_ts = span_hi
            lo = max(rec.ts, span_lo)
            hi = min(end_ts, span_hi)
            if hi < lo:
                hi = lo
            tool_ivs.append((lo, hi))
            if _is_test_run(rec.event):
                test_ivs.append((lo, hi))
        if not valid:
            llm_td[phase] = test_td[phase] = None
            continue
        llm_td[phase] = phase_len - _union(tool_ivs)
        test_td[phase] = _union(test_ivs)

    def secs(value: timedelta | None) -> float | None:
        return None if value is None else value.total_seconds()

    other_s: float | None = None
    if duration_s is not None:
        usable = True
        parts = timedelta(0)
        for phase in (1, 2):
            if phase_td[phase] is None:
                continue
            if llm_td[phase] is None or test_td[phase] is None:
                usable = False
                break
            parts += llm_td[phase] + test_td[phase]
        if usable:
            other_s = duration_s - parts.total_seconds()

    activity = ""
    if activity_on:
        activity = "Other"
        if recs:
            latest = recs[-1]
            sid = latest.session
            if sid in spans:
                phase = sessions[sid][0]
                if latest.type == "tool_use":
                    if _is_test_run(latest.event):
                        activity = f"P{phase} Test"
                elif latest.type != "stop":
                    activity = f"P{phase} LLM"

    return MilestoneRollup(
        index=window.index,
        status=window.status,
        duration_s=duration_s,
        tool_calls=tool_calls,
        errors=errors,
        phases=len(phase_values),
        phase1_s=secs(phase_td[1]),
        phase2_s=secs(phase_td[2]),
        p1_llm_s=secs(llm_td[1]),
        p1_test_s=secs(test_td[1]),
        p2_llm_s=secs(llm_td[2]),
        p2_test_s=secs(test_td[2]),
        other_s=other_s,
        activity=activity,
    )


def build_rollup(
    lifecycle: list[dict],
    cli_events: list[dict],
    now: datetime | None = None,
) -> list[MilestoneRollup]:
    """One :class:`MilestoneRollup` per milestone window, in window order."""
    windows = milestone_windows(lifecycle)
    stamped: list[_Rec] = []
    for event in cli_events:
        if event.get("foreman_session") is False:
            continue
        ts = _parse_ts(event.get("timestamp"))
        if ts is None:
            continue
        stamped.append(_Rec(ts, event))

    if now is not None and now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    rows: list[MilestoneRollup] = []
    for window in windows:
        recs = [
            rec
            for rec in stamped
            if rec.ts >= window.start and (window.end is None or rec.ts <= window.end)
        ]
        recs.sort(key=lambda rec: rec.ts)  # stable: file order among equals

        if window.end is not None or now is None:
            rows.append(_rollup_row(window, recs, window.duration_s, None, False))
            continue

        latest_ts = max([window.start] + [rec.ts for rec in recs])
        if (now - latest_ts).total_seconds() > STALE_AFTER_S:
            row = _rollup_row(window, recs, None, None, False)
            rows.append(
                MilestoneRollup(**{**row.__dict__, "activity": "(stale)"})
            )
            continue

        now_eff = max(now, latest_ts)
        grow: tuple[str, datetime] | None = None
        if recs and recs[-1].type != "stop" and recs[-1].session is not None:
            grow = (recs[-1].session, now_eff)
        duration_s = (now_eff - window.start).total_seconds()
        rows.append(_rollup_row(window, recs, duration_s, grow, True))
    return rows


def load_rollup(
    project_dir: Path, thread: str | None = None, now: datetime | None = None
) -> list[MilestoneRollup]:
    """Resolve the streams under ``project_dir``, read them and build the rollup."""
    lifecycle_path, cli_path = resolve_event_sources(project_dir, thread)
    return build_rollup(read_jsonl(lifecycle_path), read_jsonl(cli_path), now)


# --------------------------------------------------------------------------
# Build-workspace discovery
# --------------------------------------------------------------------------


@dataclass
class ProjectInfo:
    """One project directory under a workspace root."""

    name: str
    path: Path
    milestones: int
    latest_status: str
    modified: float


def _newest_stream_mtime(claude_dir: Path) -> float:
    """Newest ``st_mtime`` across ``claude_dir/*.jsonl``; ``0.0`` if none."""
    newest = 0.0
    for candidate in claude_dir.glob("*.jsonl"):
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            continue
        if mtime > newest:
            newest = mtime
    return newest


def list_projects(root: Path) -> list[ProjectInfo]:
    """Discover the projects (subdirectories holding ``.claude/``) under ``root``.

    Newest ``.claude/*.jsonl`` first, ties by name. Raises ``OSError`` only if
    ``root`` itself cannot be listed.
    """
    entries = sorted(root.iterdir())
    projects: list[ProjectInfo] = []
    for entry in entries:
        claude_dir = entry / ".claude"
        try:
            if not entry.is_dir() or not claude_dir.is_dir():
                continue
        except OSError:
            continue
        milestones = 0
        latest_status = ""
        modified = 0.0
        try:
            modified = _newest_stream_mtime(claude_dir)
            windows = load_rollup(entry, thread=None)
            milestones = len(windows)
            if windows:
                latest_status = windows[-1].status or ""
        except OSError:
            milestones = 0
            latest_status = ""
        projects.append(
            ProjectInfo(
                name=entry.name,
                path=entry,
                milestones=milestones,
                latest_status=latest_status,
                modified=modified,
            )
        )
    projects.sort(key=lambda p: (-p.modified, p.name))
    return projects


# --------------------------------------------------------------------------
# Chronological feed
# --------------------------------------------------------------------------


@dataclass
class FollowEvent:
    """One line of the chronological feed."""

    kind: str  # "milestone_start"|"milestone_end"|"tool"|"write"|"prompt"|"stop"
    ts: datetime
    milestone: int | None
    label: str = ""
    phase: int | None = None
    is_error: bool = False


def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None:
    """Index of the first window, in start order, with ``start <= ts <= end``."""
    for window in sorted(windows, key=lambda w: w.start):
        if window.start <= ts and (window.end is None or ts <= window.end):
            return window.index
    return None


def _label(value: object) -> str:
    return value if isinstance(value, str) else ""


def _write_label(record: dict) -> str | None:
    """Comma-joined basenames of a ``tool_use``'s ``str`` write paths, or ``None``."""
    writes = record.get("writes")
    if not isinstance(writes, list):
        return None
    names = [Path(p).name for p in writes if isinstance(p, str)]
    if not names:
        return None
    return ", ".join(names)


def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]:
    """Merge lifecycle and CLI records into one list of events sorted by ``ts``."""
    windows = milestone_windows(lifecycle)
    feed: list[FollowEvent] = []

    for record in lifecycle:
        kind = record.get("event_type")
        if kind not in ("MILESTONE_START", "MILESTONE_END"):
            continue
        index = record.get("milestone_index")
        ts = _parse_ts(record.get("timestamp"))
        if index is None or ts is None:
            continue
        if kind == "MILESTONE_START":
            feed.append(FollowEvent("milestone_start", ts, index))
        else:
            feed.append(
                FollowEvent("milestone_end", ts, index, label=_label(record.get("status")))
            )

    stamped: list[_Rec] = []
    for event in cli_events:
        if event.get("foreman_session") is False:
            continue
        ts = _parse_ts(event.get("timestamp"))
        if ts is None:
            continue
        stamped.append(_Rec(ts, event))
    stamped.sort(key=lambda rec: rec.ts)  # stable: file order among ties

    # A phase prompt pairs with the earliest later ``stop`` of its session.
    paired_stops: set[int] = set()
    for pos, rec in enumerate(stamped):
        if rec.type != "user_prompt_submit" or rec.session is None:
            continue
        if prompt_phase(rec.event) is None:
            continue
        for later in range(pos + 1, len(stamped)):
            cand = stamped[later]
            if cand.type == "stop" and cand.session == rec.session:
                paired_stops.add(later)
                break

    # Label of each writing ``tool_use``, by id; the earliest result consumes it.
    pending_writes: dict[str, str] = {}
    for rec in stamped:
        if rec.type != "tool_use":
            continue
        tid = rec.event.get("tool_use_id")
        label = _write_label(rec.event)
        if isinstance(tid, str) and label is not None:
            pending_writes.setdefault(tid, label)

    for pos, rec in enumerate(stamped):
        milestone = attribute_milestone(rec.ts, windows)
        event = rec.event
        if rec.type == "tool_use":
            feed.append(
                FollowEvent("tool", rec.ts, milestone, label=_label(event.get("tool_name")))
            )
        elif rec.type == "tool_result":
            if event.get("is_error"):
                feed.append(
                    FollowEvent(
                        "tool",
                        rec.ts,
                        milestone,
                        label=_label(event.get("tool_name")),
                        is_error=True,
                    )
                )
            tid = event.get("tool_use_id")
            if isinstance(tid, str) and tid in pending_writes:
                feed.append(
                    FollowEvent("write", rec.ts, milestone, label=pending_writes.pop(tid))
                )
        elif rec.type == "user_prompt_submit":
            phase = prompt_phase(event)
            if phase is not None:
                feed.append(FollowEvent("prompt", rec.ts, milestone, phase=phase))
        elif rec.type == "stop":
            if rec.session is None or pos in paired_stops:
                feed.append(FollowEvent("stop", rec.ts, milestone))

    feed.sort(key=lambda e: e.ts)  # stable: lifecycle, then CLI in emission order
    return feed


def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]:
    """Resolve the streams under ``project_dir``, read them and build the feed."""
    lifecycle_path, cli_path = resolve_event_sources(project_dir, thread)
    return build_feed(read_jsonl(lifecycle_path), read_jsonl(cli_path))
