"""Tests for the read-only data layer (delta_tui/data.py)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import delta_tui
from delta_tui.data import (
    MilestoneRollup,
    FollowEvent,
    MilestoneWindow,
    ProjectInfo,
    attribute_milestone,
    build_feed,
    build_rollup,
    list_projects,
    load_feed,
    load_rollup,
    milestone_windows,
    prompt_phase,
    read_jsonl,
    resolve_event_sources,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
BASE = "2026-01-01T10:00:00Z"
PHASE1 = "Do it.\n\nThis invocation is Phase 1 (Implement) of the protocol."
PHASE2 = "Do it.\n\nThis invocation is Phase 2 (Finalize) of the protocol."


def ts(seconds: float) -> str:
    """ISO timestamp `seconds` after 10:00:00Z (all within one hour)."""
    total = int(seconds)
    return f"2026-01-01T10:{total // 60:02d}:{total % 60:02d}Z"


def start(index: int, stamp: str = BASE) -> dict:
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": stamp}


def end(index: int, stamp: str, status: str = "complete", duration: float = 1.0) -> dict:
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "status": status,
        "duration_seconds": duration,
        "timestamp": stamp,
    }


def tool_use(t, session="s", use_id="u", name="Read", tool_input=None, **extra) -> dict:
    rec = {
        "type": "tool_use",
        "tool_name": name,
        "timestamp": ts(t) if not isinstance(t, str) else t,
        "session_id": session,
        "tool_input": tool_input if tool_input is not None else {},
    }
    if use_id is not None:
        rec["tool_use_id"] = use_id
    rec.update(extra)
    return rec


def tool_result(t, session="s", use_id="u", **extra) -> dict:
    rec = {
        "type": "tool_result",
        "timestamp": ts(t) if not isinstance(t, str) else t,
        "session_id": session,
        "tool_use_id": use_id,
    }
    rec.update(extra)
    return rec


def prompt(t, session, text, **extra) -> dict:
    rec = {
        "type": "user_prompt_submit",
        "timestamp": ts(t) if not isinstance(t, str) else t,
        "session_id": session,
        "prompt": text,
    }
    rec.update(extra)
    return rec


def stop(t, session, **extra) -> dict:
    rec = {"type": "stop", "timestamp": ts(t), "session_id": session}
    rec.update(extra)
    return rec


def one_window(events: list[dict]) -> MilestoneRollup:
    rows = build_rollup([start(1), end(1, ts(600))], events)
    assert len(rows) == 1
    return rows[0]


def write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


# --------------------------------------------------------------------------
# Dataclasses and exports
# --------------------------------------------------------------------------


def test_dataclass_fields_in_order():
    assert list(MilestoneWindow.__dataclass_fields__) == [
        "index", "start", "end", "status", "duration_s",
    ]
    assert list(MilestoneRollup.__dataclass_fields__) == [
        "index", "status", "duration_s", "tool_calls", "errors", "phases",
        "phase1_s", "phase2_s", "test_s", "other_tool_s", "model_s",
    ]


def test_all_exports():
    expected = {
        "MilestoneWindow", "MilestoneRollup", "read_jsonl", "resolve_event_sources",
        "milestone_windows", "prompt_phase", "build_rollup", "load_rollup",
        "ProjectInfo", "list_projects",
    }
    assert expected <= set(delta_tui.__all__)
    for name in expected:
        assert getattr(delta_tui, name) is getattr(delta_tui.data, name)
    for screen in ("RollupScreen", "SelectionScreen", "FeedScreen"):
        assert screen not in delta_tui.__all__


# --------------------------------------------------------------------------
# Read-only + fixture baseline
# --------------------------------------------------------------------------


def _snapshot(root: Path) -> dict[str, tuple[bytes, int, int]]:
    snap = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            st = path.stat()
            snap[str(path)] = (
                hashlib.sha256(path.read_bytes()).digest(), st.st_size, st.st_mtime_ns,
            )
    return snap


def test_load_rollup_is_read_only():
    before = _snapshot(FIXTURE)
    assert before
    load_rollup(FIXTURE)
    load_rollup(FIXTURE, "sample-thread")
    assert _snapshot(FIXTURE) == before


def test_sample_run_baseline():
    rows = load_rollup(FIXTURE)
    assert rows == [
        MilestoneRollup(1, "complete", 42.5, 2, 1, 1, 0.0, None, 0.0, 0.0, 0.0),
        MilestoneRollup(2, "complete", 63.0, 1, 0, 1, 0.0, None, 0.0, 0.0, 0.0),
        MilestoneRollup(3, "", None, 1, 0, 0, None, None, None, None, None),
    ]


# --------------------------------------------------------------------------
# Windows
# --------------------------------------------------------------------------


def test_interrupted_window():
    lifecycle = [start(1, ts(0)), start(2, ts(60)), end(2, ts(120), duration=60.0)]
    events = [tool_use(30, use_id="a"), tool_use(90, use_id="b")]
    windows = milestone_windows(lifecycle)
    assert windows[0].end == datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc)
    assert windows[0].status == "interrupted"
    assert windows[0].duration_s is None
    assert windows[1].status == "complete"
    assert windows[1].duration_s == 60.0
    assert [r.tool_calls for r in build_rollup(lifecycle, events)] == [1, 1]


def test_resumed_milestone_interrupted():
    lifecycle = [start(1, ts(0)), start(1, ts(60)), end(1, ts(120))]
    events = [tool_use(30, use_id="a"), tool_use(90, use_id="b")]
    windows = milestone_windows(lifecycle)
    assert [w.index for w in windows] == [1, 1]
    assert windows[0].status == "interrupted" and windows[0].duration_s is None
    assert windows[0].end == windows[1].start
    assert windows[1].status == "complete"
    assert [r.tool_calls for r in build_rollup(lifecycle, events)] == [1, 1]


def test_orphan_end_gives_no_window():
    assert milestone_windows([end(1, ts(10))]) == []
    assert build_rollup([end(1, ts(10))], [tool_use(5)]) == []


def test_late_end_discarded():
    lifecycle = [start(1, ts(0)), start(2, ts(10)), end(2, ts(20)), end(1, ts(30))]
    windows = milestone_windows(lifecycle)
    assert len(windows) == 2
    assert (windows[0].index, windows[0].status, windows[0].duration_s) == (1, "interrupted", None)
    assert windows[0].end == windows[1].start
    assert (windows[1].index, windows[1].status) == (2, "complete")


def test_open_window_stays_open():
    (window,) = milestone_windows([start(1, ts(0))])
    assert (window.end, window.status, window.duration_s) == (None, "", None)


def test_windows_sorted_by_start():
    lifecycle = [start(2, ts(60)), end(2, ts(70)), start(1, ts(0)), end(1, ts(10))]
    # file order creates START 2 first, then START 1 interrupts nothing open
    assert [w.start for w in milestone_windows(lifecycle)] == sorted(
        w.start for w in milestone_windows(lifecycle)
    )
    assert [w.index for w in milestone_windows(lifecycle)] == [1, 2]


def test_missing_fields_skipped():
    lifecycle = [
        {"event_type": "MILESTONE_START", "timestamp": ts(0)},
        {"event_type": "MILESTONE_START", "milestone_index": 1},
    ]
    assert milestone_windows(lifecycle) == []


def test_unparseable_timestamp():
    lifecycle = [start(1, "not-a-time"), start(2, ts(0)), end(2, ts(60))]
    windows = milestone_windows(lifecycle)
    assert [w.index for w in windows] == [2]
    events = [tool_use("not-a-time", use_id="x"), tool_use(10, use_id="y")]
    assert [r.tool_calls for r in build_rollup(lifecycle, events)] == [1]
    # an END with an unparseable timestamp leaves its window open
    (w,) = milestone_windows([start(1, ts(0)), end(1, "garbage")])
    assert w.end is None


def test_naive_timestamp_is_utc():
    (w,) = milestone_windows([start(1, "2026-01-01T10:00:00")])
    assert w.start == datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# foreman_session
# --------------------------------------------------------------------------


def _foreman_events(**kw) -> list[dict]:
    return [
        tool_use(10, session="y", use_id="t1", foreman_session=True),
        tool_use(11, session="y", use_id="t2", foreman_session=False),
        tool_result(12, session="y", use_id="t2", is_error=True, foreman_session=False),
        prompt(13, "x", PHASE1, foreman_session=False),
    ]


def test_foreman_session_false_filtered():
    row = one_window(_foreman_events())
    assert (row.tool_calls, row.errors, row.phases) == (1, 0, 0)
    assert row.phase1_s is None


def test_foreman_session_key_missing_counted():
    events = _foreman_events()
    for e in events:
        e.pop("foreman_session")
    row = one_window(events)
    assert (row.tool_calls, row.errors, row.phases) == (2, 1, 1)
    assert row.phase1_s == 0.0


def test_foreman_session_non_false_values_counted():
    events = [
        tool_use(10, use_id="a", foreman_session=None),
        tool_use(11, use_id="b", foreman_session=0),
        tool_use(12, use_id="c", foreman_session="false"),
    ]
    assert one_window(events).tool_calls == 3


# --------------------------------------------------------------------------
# Window edges and counts
# --------------------------------------------------------------------------


def edge_rollup(events: list[dict]) -> MilestoneRollup:
    rows = build_rollup(
        [start(1, "2026-01-01T10:00:00Z"), end(1, "2026-01-01T10:01:00Z")], events
    )
    return rows[0]


def test_edges_inclusive():
    row = edge_rollup([
        tool_use("2026-01-01T10:00:00Z", use_id="a"),
        tool_use("2026-01-01T10:01:00Z", use_id="b"),
        tool_use("2026-01-01T10:01:01Z", use_id="c"),
        tool_use("2026-01-01T09:59:59Z", use_id="d"),
    ])
    assert row.tool_calls == 2


def test_prompt_stop_result_counts():
    row = edge_rollup([
        prompt(10, "a", PHASE1),
        stop(20, "a"),
        tool_result(15, session="a", use_id="z", is_error=False),
    ])
    assert (row.phases, row.tool_calls, row.errors) == (1, 0, 0)


def test_camel_case_is_error_ignored():
    row = edge_rollup([tool_result(10, isError=True)])
    assert row.errors == 0
    assert edge_rollup([tool_result(10, is_error=True)]).errors == 1


def test_timezone_offsets():
    inside = edge_rollup([tool_use("2026-01-01T12:00:30+02:00")])
    outside = edge_rollup([tool_use("2026-01-01T10:00:30+02:00")])
    assert inside.tool_calls == 1
    assert outside.tool_calls == 0


# --------------------------------------------------------------------------
# prompt_phase
# --------------------------------------------------------------------------


@pytest.mark.parametrize("n", [1, 2, 3])
def test_prompt_phase_numbers(n):
    assert prompt_phase({"prompt": f"x\nThis invocation is Phase {n} (Foo)"}) == n


def test_prompt_phase_none_cases():
    assert prompt_phase({"prompt": "<task-notification> This invocation is Phase 2"}) is None
    assert prompt_phase({"prompt": "please fix the bug"}) is None
    assert prompt_phase({}) is None
    assert prompt_phase({"prompt": 5}) is None
    assert prompt_phase({"prompt": None}) is None
    assert prompt_phase({"prompt": ["This invocation is Phase 1"]}) is None


def test_distinct_phase_count():
    row = one_window([
        prompt(10, "a", PHASE1),
        prompt(20, "a", "<task-notification> This invocation is Phase 2"),
        prompt(30, "b", PHASE1),
        prompt(40, "c", PHASE2),
        {"type": "user_prompt_submit", "timestamp": ts(50), "session_id": "d"},
    ])
    assert row.phases == 2


# --------------------------------------------------------------------------
# Phase times
# --------------------------------------------------------------------------


def test_phase_case1_notice_and_retry():
    events = [
        prompt(10, "a", PHASE1),
        stop(70, "a"),
        prompt(80, "a", "<task-notification> This invocation is Phase 2"),
        stop(90, "a"),
        prompt(120, "b", PHASE1),
        stop(150, "b"),
        prompt(180, "c", PHASE2),
        stop(225, "c"),
    ]
    row = one_window(events)
    assert row.phase1_s == 110.0
    assert row.phase2_s == 45.0
    without_c = one_window([e for e in events if e["session_id"] != "c"])
    assert without_c.phase1_s == 110.0
    assert without_c.phase2_s is None


def test_phase_case2_merged_split():
    events = [
        prompt(0, "a", PHASE1),
        tool_use(10, "a", "t1", "Bash", {"command": ".venv/bin/pytest -q"}),
        tool_result(40, "a", "t1"),
        tool_use(20, "a", "t2", "Read"),
        tool_result(25, "a", "t2"),
        tool_use(50, "a", "t3", "Bash", {"command": "git status"}),
        tool_result(60, "a", "t3"),
        tool_use(70, "a", "t4", "Read"),
        tool_result(80, "a", "t4"),
        tool_use(75, "a", "t5", "Read"),
        tool_result(85, "a", "t5"),
        stop(120, "a"),
        prompt(130, "c", PHASE2),
        tool_use(140, "c", "t6", "Bash", {"command": "python -m pytest tests"}),
        tool_result(170, "c", "t6"),
        stop(180, "c"),
    ]
    row = one_window(events)
    assert row.phase1_s == 120.0
    assert row.test_s == 30.0
    assert row.other_tool_s == 25.0
    assert row.model_s == 65.0
    assert row.phase2_s == 50.0
    assert row.test_s + row.other_tool_s + row.model_s == row.phase1_s


def test_phase_case3_missing_tool_use_id():
    row = one_window([
        prompt(0, "a", PHASE1),
        tool_use(10, "a", None, "Bash", {"command": "pytest"}),
        tool_result(40, "a", "whatever"),
        stop(60, "a"),
    ])
    assert row.phase1_s == 60.0
    assert (row.test_s, row.other_tool_s, row.model_s) == (None, None, None)


def test_phase_case3_non_string_tool_use_id():
    row = one_window([
        prompt(0, "a", PHASE1),
        tool_use(10, "a", 7, "Read"),
        stop(60, "a"),
    ])
    assert row.phase1_s == 60.0
    assert row.model_s is None


def test_phase_case4_unfinished_call():
    row = one_window([
        prompt(0, "a", PHASE1),
        tool_use(30, "a", "t1", "Bash", {"command": "uv run pytest"}),
        tool_use(40, "a", "t2", "Read"),
        tool_result(45, "a", "t2"),
    ])
    assert row.phase1_s == 45.0
    assert row.test_s == 15.0
    assert row.other_tool_s == 0.0
    assert row.model_s == 30.0


def _split_for(name: str, tool_input) -> MilestoneRollup:
    return one_window([
        prompt(0, "a", PHASE1),
        tool_use(10, "a", "t1", name, tool_input),
        tool_result(20, "a", "t1"),
        stop(30, "a"),
    ])


@pytest.mark.parametrize(
    "command", [".venv/bin/pytest -q tests/test_data.py", "python -m pytest"]
)
def test_phase_case5_test_runs(command):
    row = _split_for("Bash", {"command": command})
    assert (row.test_s, row.other_tool_s, row.model_s) == (10.0, 0.0, 20.0)


@pytest.mark.parametrize(
    "name,tool_input",
    [
        ("Bash", {"command": "ls .pytest_cache"}),
        ("Bash", {"command": "git diff"}),
        ("Read", {"command": "pytest"}),
        ("Bash", "null-sentinel"),
        ("Bash", "ls"),
        ("Bash", {"command": 5}),
        ("Bash", {}),
    ],
)
def test_phase_case5_other_tool(name, tool_input):
    if tool_input == "null-sentinel":
        # tool_input explicitly null: build the record by hand
        events = [
            prompt(0, "a", PHASE1),
            {**tool_use(10, "a", "t1", name), "tool_input": None},
            tool_result(20, "a", "t1"),
            stop(30, "a"),
        ]
        row = one_window(events)
    else:
        row = _split_for(name, tool_input)
    assert (row.test_s, row.other_tool_s, row.model_s) == (0.0, 10.0, 20.0)


def test_phase_case5_absent_tool_input():
    rec = tool_use(10, "a", "t1", "Bash")
    del rec["tool_input"]
    row = one_window([
        prompt(0, "a", PHASE1), rec, tool_result(20, "a", "t1"), stop(30, "a"),
    ])
    assert (row.test_s, row.other_tool_s, row.model_s) == (0.0, 10.0, 20.0)


def test_phase_case6_typed_prompt_first():
    row = one_window([
        prompt(0, "a", "just a typed prompt"),
        prompt(15, "a", PHASE1),
        stop(70, "a"),
    ])
    assert row.phase1_s == 55.0


def test_results_paired_by_id_not_order():
    row = one_window([
        prompt(0, "a", PHASE1),
        tool_use(10, "a", "first", "Bash", {"command": "pytest"}),
        tool_use(20, "a", "second", "Read"),
        tool_result(30, "a", "second"),
        tool_result(50, "a", "first"),
        stop(60, "a"),
    ])
    assert row.test_s == 40.0
    assert row.other_tool_s == 0.0
    assert row.model_s == 20.0


def test_call_clipped_to_span():
    row = one_window([
        tool_use(5, "a", "early", "Read"),
        tool_result(8, "a", "early"),
        prompt(10, "a", PHASE1),
        tool_use(20, "a", "late", "Read"),
        tool_result(500, "other", "late"),
        stop(30, "a"),
    ])
    # "early" lies before the span; "late" is clipped to the span end (30)
    assert row.phase1_s == 20.0
    assert row.other_tool_s == 10.0
    assert row.model_s == 10.0


def test_phase_prompt_without_session_opens_no_span():
    row = one_window([
        {"type": "user_prompt_submit", "timestamp": ts(0), "prompt": PHASE1},
        stop(50, "a"),
    ])
    assert row.phases == 1
    assert row.phase1_s is None


def test_overlapping_sessions_union():
    row = one_window([
        prompt(0, "a", PHASE1), stop(50, "a"),
        prompt(30, "b", PHASE1), stop(80, "b"),
    ])
    assert row.phase1_s == 80.0


def test_span_extends_to_latest_record():
    row = one_window([
        prompt(0, "a", PHASE1), stop(10, "a"), tool_result(40, "a", "q"),
    ])
    assert row.phase1_s == 40.0


# --------------------------------------------------------------------------
# resolve_event_sources and read_jsonl
# --------------------------------------------------------------------------


def _touch(path: Path, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("")
    os.utime(path, (mtime, mtime))


def test_resolver_tuple_order(tmp_path):
    claude = tmp_path / ".claude"
    _touch(claude / "a.jsonl", 100)
    expected_cli = tmp_path / ".claude" / "claude_code_events.jsonl"
    assert resolve_event_sources(tmp_path) == (claude / "a.jsonl", expected_cli)
    assert resolve_event_sources(tmp_path, "a") == (claude / "a.jsonl", expected_cli)


def test_resolver_newest_lifecycle_ignores_newer_hook_log(tmp_path):
    claude = tmp_path / ".claude"
    _touch(claude / "old.jsonl", 100)
    _touch(claude / "new.jsonl", 200)
    _touch(claude / "claude_code_events.jsonl", 300)
    assert resolve_event_sources(tmp_path)[0] == claude / "new.jsonl"
    # and the other way around: the older one is not picked just by name
    _touch(claude / "old.jsonl", 250)
    assert resolve_event_sources(tmp_path)[0] == claude / "old.jsonl"


def test_resolver_named_thread_even_if_other_newer(tmp_path):
    claude = tmp_path / ".claude"
    _touch(claude / "mine.jsonl", 100)
    _touch(claude / "other.jsonl", 500)
    lifecycle, cli = resolve_event_sources(tmp_path, "mine")
    assert lifecycle == claude / "mine.jsonl"
    assert cli == claude / "claude_code_events.jsonl"


def test_resolver_directory_candidate(tmp_path):
    claude = tmp_path / ".claude"
    _touch(claude / "file.jsonl", 100)
    (claude / "dir.jsonl").mkdir()
    os.utime(claude / "dir.jsonl", (200, 200))
    lifecycle, _ = resolve_event_sources(tmp_path)
    assert lifecycle == claude / "dir.jsonl"
    with pytest.raises(OSError):
        load_rollup(tmp_path)


def test_resolver_errors(tmp_path):
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path)
    assert str(exc.value) == f".claude directory not found: {tmp_path / '.claude'}"
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, "t")
    assert str(exc.value) == f".claude directory not found: {tmp_path / '.claude'}"

    claude = tmp_path / ".claude"
    claude.mkdir()
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, "t")
    assert str(exc.value) == f"Lifecycle file not found: {claude / 't.jsonl'}"

    _touch(claude / "claude_code_events.jsonl", 100)
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path)
    assert str(exc.value) == f"No lifecycle candidate found in {claude}"


def test_claude_regular_file(tmp_path):
    (tmp_path / ".claude").write_text("not a directory")
    expected = f".claude directory not found: {tmp_path / '.claude'}"
    for thread in (None, "t"):
        with pytest.raises(FileNotFoundError) as exc:
            resolve_event_sources(tmp_path, thread)
        assert str(exc.value) == expected


def test_read_jsonl_missing_and_directory(tmp_path):
    assert read_jsonl(tmp_path / "nope.jsonl") == []
    with pytest.raises(OSError):
        read_jsonl(tmp_path)


def test_read_jsonl_bad_bytes_and_lines(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_bytes(
        b'{"a": 1}\n'
        b"not json at all\n"
        b"[1, 2]\n"
        b'"just a string"\n'
        b"\n"
        b'{"s": "bad\xff\xfebytes"}\n'
        b"\xff\xfe garbage line\n"
        b'{"b": 2}\n'
    )
    records = read_jsonl(path)
    assert records == [{"a": 1}, {"s": "bad��bytes"}, {"b": 2}]


def test_load_rollup_on_tmp_copy_matches_fixture(tmp_path):
    shutil.copytree(FIXTURE, tmp_path / "proj")
    assert load_rollup(tmp_path / "proj") == load_rollup(FIXTURE)
    assert load_rollup(tmp_path / "proj", "sample-thread") == load_rollup(FIXTURE)


# --------------------------------------------------------------------------
# Project discovery (M3)
# --------------------------------------------------------------------------

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


def _make_stream(project: Path, name: str, records: list[dict], mtime: float | None = None) -> Path:
    path = project / ".claude" / name
    write_jsonl(path, records)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _copy_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


def test_project_info_fields_in_order():
    assert list(ProjectInfo.__dataclass_fields__) == [
        "name", "path", "milestones", "latest_status", "modified",
    ]


def test_list_projects_fixture_counts_and_skips_non_project():
    infos = {i.name: i for i in list_projects(SAMPLE_ROOT)}
    assert set(infos) == {"alpha", "beta"}
    assert (infos["alpha"].milestones, infos["alpha"].latest_status) == (2, "complete")
    assert (infos["beta"].milestones, infos["beta"].latest_status) == (1, "")
    assert infos["alpha"].path == SAMPLE_ROOT / "alpha"
    assert infos["alpha"].modified > 0


def test_list_projects_is_read_only():
    before = _snapshot(SAMPLE_ROOT)
    assert before
    list_projects(SAMPLE_ROOT)
    assert _snapshot(SAMPLE_ROOT) == before


@pytest.mark.parametrize("newer", ["alpha", "beta"])
def test_list_projects_newest_first(tmp_path, newer):
    root = _copy_root(tmp_path)
    older = "beta" if newer == "alpha" else "alpha"
    for name, when in ((newer, 2_000_000_000), (older, 1_000_000_000)):
        for stream in (root / name / ".claude").glob("*.jsonl"):
            os.utime(stream, (when, when))
    assert [i.name for i in list_projects(root)] == [newer, older]


def test_list_projects_tie_breaks_by_name(tmp_path):
    for name in ("zeta", "beta", "alpha", "gamma"):
        _make_stream(tmp_path / name, "t.jsonl", [start(1)], mtime=1_500_000_000)
    assert [i.name for i in list_projects(tmp_path)] == ["alpha", "beta", "gamma", "zeta"]


@pytest.mark.parametrize("newest", ["a.jsonl", "b.jsonl", "c.jsonl"])
def test_modified_is_newest_stream_mtime(tmp_path, newest):
    project = tmp_path / "p"
    times = {"a.jsonl": 1_000_000_000, "b.jsonl": 1_000_000_100, "c.jsonl": 1_000_000_200}
    times[newest] = 1_900_000_000
    for name, when in times.items():
        _make_stream(project, name, [start(1)], mtime=when)
    (info,) = list_projects(tmp_path)
    assert info.modified == 1_900_000_000


def test_streamless_project_sorts_last(tmp_path):
    (tmp_path / "aaa" / ".claude").mkdir(parents=True)
    _make_stream(tmp_path / "zzz", "t.jsonl", [start(1)], mtime=1_000_000_000)
    infos = list_projects(tmp_path)
    assert [i.name for i in infos] == ["zzz", "aaa"]
    assert (infos[1].modified, infos[1].milestones, infos[1].latest_status) == (0.0, 0, "")


def test_permission_failure_isolated(tmp_path):
    root = _copy_root(tmp_path)
    locked = root / "locked"
    (locked / ".claude").mkdir(parents=True)
    locked.chmod(0)
    try:
        if os.access(locked / ".claude", os.F_OK):
            pytest.skip("chmod 000 is not enforced for this user")
        assert {i.name for i in list_projects(root)} == {"alpha", "beta"}
    finally:
        locked.chmod(0o755)


def test_unreadable_stream_degrades_that_project_only(tmp_path):
    root = _copy_root(tmp_path)
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    infos = {i.name: i for i in list_projects(root)}
    assert set(infos) == {"alpha", "beta", "gamma"}
    assert (infos["gamma"].milestones, infos["gamma"].latest_status) == (0, "")
    assert infos["alpha"].milestones == 2


def test_latest_status_is_last_window_not_first(tmp_path):
    stream = _make_stream(tmp_path / "p", "t.jsonl", [start(1, ts(0)), start(2, ts(10))])
    (info,) = list_projects(tmp_path)
    assert (info.milestones, info.latest_status) == (2, "")
    with open(stream, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(end(2, ts(20))) + "\n")
    (info,) = list_projects(tmp_path)
    assert info.latest_status == "complete"


def test_list_projects_unlistable_root_raises(tmp_path):
    with pytest.raises(OSError):
        list_projects(tmp_path / "missing")


# --------------------------------------------------------------------------
# Feed (M4)
# --------------------------------------------------------------------------


def dt(seconds: float) -> datetime:
    return datetime(2026, 1, 1, 10, tzinfo=timezone.utc) + timedelta(seconds=seconds)


def feed_of(events: list[dict], lifecycle: list[dict] | None = None) -> list[FollowEvent]:
    return build_feed(lifecycle if lifecycle is not None else [start(1), end(1, ts(600))], events)


def only_cli(feed: list[FollowEvent]) -> list[FollowEvent]:
    return [e for e in feed if e.kind not in ("milestone_start", "milestone_end")]


def test_feed_exports_and_fields():
    assert list(FollowEvent.__dataclass_fields__) == [
        "kind", "ts", "milestone", "label", "phase", "is_error",
    ]
    for name in ("MilestoneWindow", "MilestoneRollup", "read_jsonl", "resolve_event_sources",
                 "milestone_windows", "prompt_phase", "build_rollup", "load_rollup",
                 "ProjectInfo", "list_projects",
                 "FollowEvent", "attribute_milestone", "build_feed", "load_feed"):
        assert name in delta_tui.__all__
        assert getattr(delta_tui, name) is getattr(delta_tui.data, name)
    for screen in ("RollupScreen", "SelectionScreen", "FeedScreen"):
        assert screen not in delta_tui.__all__


def _win(index, s, e):
    return MilestoneWindow(index, dt(s), None if e is None else dt(e), "", None)


def test_attribute_milestone_first_in_start_order_and_open():
    windows = [_win(1, 0, 10), _win(2, 10, 20), _win(3, 30, None)]
    assert attribute_milestone(dt(5), windows) == 1
    assert attribute_milestone(dt(10), windows) == 1  # shared instant: earliest window
    assert attribute_milestone(dt(15), windows) == 2
    assert attribute_milestone(dt(25), windows) is None
    assert attribute_milestone(dt(30), windows) == 3
    assert attribute_milestone(dt(9999), windows) == 3  # open window is unbounded
    assert attribute_milestone(dt(1), []) is None


def test_build_feed_sample_run_ordered_and_read_only():
    before = _snapshot(FIXTURE)
    feed = load_feed(FIXTURE)
    assert _snapshot(FIXTURE) == before
    assert [e.ts for e in feed] == sorted(e.ts for e in feed)
    errors = [e for e in feed if e.is_error]
    assert len(errors) == 1
    assert (errors[0].kind, errors[0].label, errors[0].milestone) == ("tool", "Edit", 1)
    starts = [e for e in feed if e.kind == "milestone_start"]
    assert [e.milestone for e in starts] == [1, 2, 3]
    ends = [e for e in feed if e.kind == "milestone_end"]
    assert [(e.milestone, e.label) for e in ends] == [(1, "complete"), (2, "complete")]


def test_feed_phase_records_and_stop_pairing():
    events = [
        prompt(10, "a", PHASE1),
        tool_use(11, session="a", use_id="1"),
        stop(12, "a"),
        prompt(13, "a", "<task-notification>done</task-notification>"),
        tool_use(14, session="a", use_id="2"),
        stop(15, "a"),
        prompt(16, "b", PHASE2),
        stop(17, "b"),
    ]
    cli = only_cli(feed_of(events))
    assert [e.kind for e in cli] == ["prompt", "tool", "stop", "tool", "prompt", "stop"]
    assert [e.phase for e in cli if e.kind == "prompt"] == [1, 2]


def test_feed_prompt_without_phase_emits_nothing():
    typed = prompt(10, "a", "please fix the bug")
    no_prompt = {"type": "user_prompt_submit", "timestamp": ts(11), "session_id": "a"}
    assert only_cli(feed_of([typed, no_prompt])) == []
    # ...and neither opens a session, so that session's stop emits nothing too.
    assert only_cli(feed_of([typed, no_prompt, stop(12, "a")])) == []


def test_feed_stop_without_session_id_emits_stop():
    no_session = {"type": "stop", "timestamp": ts(13)}
    cli = only_cli(feed_of([prompt(10, "a", "typed"), no_session]))
    assert [e.kind for e in cli] == ["stop"]


def test_feed_notice_in_session():
    events = [
        prompt(10, "a", PHASE1),
        prompt(11, "a", "<task-notification>n</task-notification>"),
        stop(12, "a"),
    ]
    assert [e.kind for e in only_cli(feed_of(events))] == ["prompt", "stop"]


def test_feed_stop_in_session_without_phase_prompt():
    events = [stop(10, "x"), prompt(11, "x", "typed"), stop(12, "x")]
    assert only_cli(feed_of(events)) == []


def test_feed_retry_phases():
    events = [
        prompt(10, "a", PHASE1),
        stop(11, "a"),
        prompt(12, "b", PHASE1),
        stop(13, "b"),
        prompt(14, "c", PHASE2),
        stop(15, "c"),
    ]
    cli = only_cli(feed_of(events))
    assert [e.phase for e in cli if e.kind == "prompt"] == [1, 1, 2]
    assert [e.kind for e in cli].count("stop") == 3


def test_feed_stop_requires_prompt_before_it():
    # A stop before its session's phase prompt is not that prompt's stop.
    events = [stop(10, "a"), prompt(11, "a", PHASE1), stop(12, "a")]
    cli = only_cli(feed_of(events))
    assert [e.kind for e in cli] == ["prompt", "stop"]
    assert cli[1].ts == dt(12)


def test_feed_interrupted_attribution():
    lifecycle = [start(1, ts(0)), start(2, ts(10)), end(2, ts(20))]
    events = [
        tool_use(5, use_id="a"),
        tool_use(10, use_id="b", name="AtBoundary"),
        tool_use(15, use_id="c", name="Inside"),
        tool_use(40, use_id="d", name="After"),
    ]
    feed = feed_of(events, lifecycle)
    by_label = {e.label: e for e in feed if e.kind == "tool"}
    assert by_label["Inside"].milestone == 2
    assert by_label["AtBoundary"].milestone == 1
    assert by_label["After"].milestone is None
    start2 = [e for e in feed if e.kind == "milestone_start" and e.milestone == 2]
    assert start2[0].milestone == 2


def test_feed_milestone_events_carry_own_index_and_skip_bad_records():
    lifecycle = [
        start(1, ts(0)),
        {"event_type": "MILESTONE_START", "milestone_index": 2, "timestamp": "not-a-time"},
        {"event_type": "MILESTONE_START", "timestamp": ts(3)},
        {"event_type": "MILESTONE_END", "milestone_index": 1, "status": "failed",
         "timestamp": ts(5)},
        {"event_type": "MILESTONE_END", "milestone_index": 1},
    ]
    feed = build_feed(lifecycle, [])
    assert [(e.kind, e.milestone, e.label) for e in feed] == [
        ("milestone_start", 1, ""),
        ("milestone_end", 1, "failed"),
    ]


def test_feed_unparseable_cli_timestamp_emits_nothing():
    assert only_cli(feed_of([tool_use("not-a-time")])) == []
    assert only_cli(feed_of([{"type": "tool_use", "tool_name": "Read"}])) == []


def test_feed_foreman_session_filtering():
    events = _foreman_events() + [stop(14, None, foreman_session=False)]
    events[-1].pop("session_id")
    cli = only_cli(feed_of(events))
    assert [(e.kind, e.label) for e in cli] == [("tool", "Read")]
    for e in events:
        e.pop("foreman_session")
    cli = only_cli(feed_of(events))
    assert [e.kind for e in cli] == ["tool", "tool", "tool", "prompt", "stop"]


def test_feed_factory_field_names():
    use = tool_use(10, use_id="a")
    camel_use = {"type": "tool_use", "toolName": "Bash", "timestamp": ts(11)}
    err = tool_result(12, use_id="a", is_error=True, tool_name="Edit")
    camel_err = {"type": "tool_result", "toolName": "Bash", "isError": True,
                 "is_error": True, "timestamp": ts(13)}
    camel_only_flag = {"type": "tool_result", "toolName": "Bash", "isError": True,
                       "timestamp": ts(14)}
    cli = only_cli(feed_of([use, camel_use, err, camel_err, camel_only_flag]))
    assert [(e.label, e.is_error) for e in cli] == [
        ("Read", False), ("", False), ("Edit", True), ("", True),
    ]
    row = one_window([tool_use(10, use_id="a"), camel_only_flag])
    assert row.errors == 0


def test_feed_success_tool_result_emits_nothing():
    events = [tool_use(10, use_id="a"), tool_result(11, use_id="a"),
              tool_result(12, use_id="a", is_error=False)]
    cli = only_cli(feed_of(events))
    assert [e.kind for e in cli] == ["tool"]


def test_feed_ordering_stable_among_ties_and_merged():
    events = [
        tool_use(20, use_id="1", name="Third"),
        tool_use(10, use_id="2", name="First"),
        tool_use(10, use_id="3", name="Second"),
    ]
    feed = feed_of(events, [start(1, ts(15)), end(1, ts(30))])
    assert [e.label for e in feed if e.kind == "tool"] == ["First", "Second", "Third"]
    assert [e.kind for e in feed] == ["tool", "tool", "milestone_start", "tool", "milestone_end"]
    assert feed[0].milestone is None


def test_load_feed_missing_and_unreadable(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path)
    claude = tmp_path / ".claude"
    (claude / "thread.jsonl").mkdir(parents=True)
    with pytest.raises(OSError):
        load_feed(tmp_path)


def test_load_feed_on_tmp_copy_matches_fixture(tmp_path):
    shutil.copytree(FIXTURE, tmp_path / "copy")
    assert load_feed(tmp_path / "copy") == load_feed(FIXTURE)
