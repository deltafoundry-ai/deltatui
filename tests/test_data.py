"""Tests for the read-only data layer (delta_tui/data.py)."""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import delta_tui
from delta_tui import (
    FollowEvent,
    attribute_milestone,
    build_feed,
    load_feed,
    MilestoneRollup,
    MilestoneWindow,
    build_rollup,
    load_rollup,
    milestone_windows,
    prompt_phase,
    read_jsonl,
    resolve_event_sources,
)
from delta_tui.data import STALE_AFTER_S

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)


# ----------------------------------------------------------------------------- helpers


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def iso(seconds: float) -> str:
    return at(seconds).isoformat()


def start(index: int, s: float) -> dict:
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": iso(s)}


def end(index: int, s: float, duration=None, status: str = "complete") -> dict:
    rec = {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "status": status,
        "timestamp": iso(s),
    }
    if duration is not None:
        rec["duration_seconds"] = duration
    return rec


def prompt(s: float, n: int, sid: str | None = "a", **extra) -> dict:
    rec = {
        "type": "user_prompt_submit",
        "timestamp": iso(s),
        "prompt": f"# Directive\n\nThis invocation is Phase {n} (Implement) of the protocol.",
    }
    if sid is not None:
        rec["session_id"] = sid
    rec.update(extra)
    return rec


def use(s: float, tid="t", cmd: str | None = None, name: str = "Read", sid="a", **extra) -> dict:
    rec: dict = {"type": "tool_use", "tool_name": name, "timestamp": iso(s)}
    if tid is not ...:
        rec["tool_use_id"] = tid
    if sid is not None:
        rec["session_id"] = sid
    if cmd is not None:
        rec["tool_name"] = "Bash" if name == "Read" else name
        rec["tool_input"] = {"command": cmd}
    rec.update(extra)
    return rec


def res(s: float, tid="t", sid="a", **extra) -> dict:
    rec: dict = {"type": "tool_result", "timestamp": iso(s), "tool_use_id": tid}
    if sid is not None:
        rec["session_id"] = sid
    rec.update(extra)
    return rec


def stop(s: float, sid="a", **extra) -> dict:
    rec = {"type": "stop", "timestamp": iso(s)}
    if sid is not None:
        rec["session_id"] = sid
    rec.update(extra)
    return rec


def roll(events, close: float | None = None, now: float | None = None, duration=None):
    """The single row of a one-window project: START 1 at 0, optional END 1 at ``close``."""
    lifecycle = [start(1, 0)]
    if close is not None:
        lifecycle.append(end(1, close, duration if duration is not None else close))
    rows = build_rollup(lifecycle, events, None if now is None else at(now))
    assert len(rows) == 1
    return rows[0]


def write_jsonl(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


# ----------------------------------------------------------------------------- exports


def test_package_exports_membership():
    for name in (
        "MilestoneWindow",
        "MilestoneRollup",
        "read_jsonl",
        "resolve_event_sources",
        "milestone_windows",
        "prompt_phase",
        "build_rollup",
        "load_rollup",
    ):
        assert name in delta_tui.__all__
        assert hasattr(delta_tui, name)


def test_dataclass_field_order():
    assert list(MilestoneWindow.__dataclass_fields__) == [
        "index",
        "start",
        "end",
        "status",
        "duration_s",
    ]
    assert list(MilestoneRollup.__dataclass_fields__) == [
        "index",
        "status",
        "duration_s",
        "tool_calls",
        "errors",
        "phases",
        "phase1_s",
        "phase2_s",
        "p1_llm_s",
        "p1_test_s",
        "p2_llm_s",
        "p2_test_s",
        "other_s",
        "activity",
    ]


# ----------------------------------------------------------------------------- (53) windows


def test_windows_pair_and_open_window():
    windows = milestone_windows([start(1, 0), end(1, 10, 10), start(2, 20)])
    assert [w.index for w in windows] == [1, 2]
    assert windows[0].status == "complete"
    assert windows[0].duration_s == 10.0
    assert windows[0].end == at(10)
    assert windows[1].end is None
    assert windows[1].status == ""
    assert windows[1].duration_s is None


@pytest.mark.parametrize("second_index", [2, 1])
def test_interrupted_window_and_tool_counts(second_index):
    lifecycle = [start(1, 0), start(second_index, 30), end(second_index, 60, 30)]
    events = [use(10, "x"), use(40, "y")]
    windows = milestone_windows(lifecycle)
    assert len(windows) == 2
    assert windows[0].index == 1
    assert windows[0].end == at(30)
    assert windows[0].status == "interrupted"
    assert windows[0].duration_s is None
    rows = build_rollup(lifecycle, events)
    assert [r.tool_calls for r in rows] == [1, 1]


def test_windows_sorted_by_start_not_file_order():
    windows = milestone_windows([start(2, 60), end(2, 70, 10), start(1, 0), end(1, 10, 10)])
    assert [w.index for w in windows] == [1, 2]
    assert windows[0].start < windows[1].start


# ----------------------------------------------------------------------------- (54) foreman_session


def test_foreman_session_false_filtered():
    events = [
        use(10, "A", foreman_session=True, sid="x"),
        use(20, "B", foreman_session=False, sid="x"),
        res(30, "B", sid="x", is_error=True, foreman_session=False),
        prompt(40, 1, sid="x", foreman_session=False),
    ]
    row = roll(events, close=60)
    assert row.tool_calls == 1
    assert row.errors == 0
    assert row.phases == 0
    assert row.phase1_s is None


def test_foreman_session_key_removed():
    events = [
        use(10, "A", sid="x"),
        use(20, "B", sid="x"),
        res(30, "B", sid="x", is_error=True),
        prompt(40, 1, sid="x"),
    ]
    row = roll(events, close=60)
    assert row.tool_calls == 2
    assert row.errors == 2
    assert row.phases == 1
    assert row.phase1_s == 0.0


def test_foreman_session_only_json_false_filters():
    events = [
        use(10, "a", foreman_session=None),
        use(11, "b", foreman_session=0),
        use(12, "c", foreman_session="false"),
    ]
    assert roll(events, close=60).tool_calls == 3


# ----------------------------------------------------------------------------- (55) edges


def test_window_edges_inclusive():
    row = roll([use(0, "a"), use(60, "b")], close=60)
    assert row.tool_calls == 2
    row = roll([use(-1, "a"), use(61, "b")], close=60)
    assert row.tool_calls == 0


def test_phase_stop_and_ok_result_count_nowhere():
    row = roll(
        [prompt(10, 1), stop(20), res(30, "z", is_error=False)],
        close=60,
    )
    assert row.phases == 1
    assert row.tool_calls == 0
    assert row.errors == 0


def test_is_error_only_not_iserror():
    row = roll([res(10, "z", isError=True)], close=60)
    assert row.errors == 0
    row = roll([res(10, "z", is_error=True)], close=60)
    assert row.errors == 1


def test_timezone_offsets():
    inside = use(0, "a")
    inside["timestamp"] = "2026-01-01T12:00:30+02:00"
    outside = use(0, "b")
    outside["timestamp"] = "2026-01-01T10:00:30+02:00"
    assert roll([inside], close=60).tool_calls == 1
    assert roll([outside], close=60).tool_calls == 0


def test_start_offset_kept():
    rec = start(1, 0)
    rec["timestamp"] = "2026-01-01T12:00:00+02:00"
    (window,) = milestone_windows([rec])
    assert window.start == datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    assert window.start.utcoffset() == timedelta(hours=2)


def test_naive_timestamp_is_utc_and_z_suffix():
    rec = start(1, 0)
    rec["timestamp"] = "2026-01-01T10:00:00"
    rec2 = start(2, 0)
    rec2["timestamp"] = "2026-01-01T10:00:05Z"
    windows = milestone_windows([rec, rec2])
    assert windows[0].start == at(0)
    assert windows[0].start.utcoffset() == timedelta(0)
    assert windows[1].start == at(5)


# ----------------------------------------------------------------------------- (56) prompt_phase


@pytest.mark.parametrize("n", [1, 2, 3])
def test_prompt_phase_sentence(n):
    assert prompt_phase({"prompt": f"x\nThis invocation is Phase {n} (Foo)"}) == n


def test_prompt_phase_rejections():
    assert prompt_phase({"prompt": "<task-notification>done"}) is None
    assert prompt_phase({"prompt": "Phase 2 next"}) is None
    assert prompt_phase({}) is None
    assert prompt_phase({"prompt": None}) is None
    assert prompt_phase({"prompt": 5}) is None
    assert prompt_phase({"prompt": "<task-notification>This invocation is Phase 2"}) is None


def test_phases_distinct_count():
    events = [
        prompt(1, 1, sid="a"),
        prompt(2, 1, sid="a", prompt="<task-notification>This invocation is Phase 1"),
        prompt(3, 1, sid="b"),
        prompt(4, 2, sid="c"),
        {"type": "user_prompt_submit", "timestamp": iso(5), "session_id": "d"},
    ]
    assert roll(events, close=60).phases == 2


# ----------------------------------------------------------------------------- (57) fixture


def test_fixture_rollup():
    rows = load_rollup(FIXTURE)
    assert len(rows) == 3
    expected = [
        (1, "complete", 42.5, 2, 2, 1, 0.0, None, 0.0, 0.0, None, None, 42.5, ""),
        (2, "complete", 63.0, 1, 1, 1, 0.0, None, 0.0, 0.0, None, None, 63.0, ""),
        (3, "", None, 1, 0, 0, None, None, None, None, None, None, None, ""),
    ]
    for row, exp in zip(rows, expected):
        assert (
            row.index,
            row.status,
            row.duration_s,
            row.tool_calls,
            row.errors,
            row.phases,
            row.phase1_s,
            row.phase2_s,
            row.p1_llm_s,
            row.p1_test_s,
            row.p2_llm_s,
            row.p2_test_s,
            row.other_s,
            row.activity,
        ) == exp


# ----------------------------------------------------------------------------- (58) resolver


def _claude(tmp_path: Path) -> Path:
    d = tmp_path / ".claude"
    d.mkdir()
    return d


def test_resolver_tuple_order_with_and_without_thread(tmp_path):
    d = _claude(tmp_path)
    (d / "t.jsonl").write_text("")
    (d / "claude_code_events.jsonl").write_text("")
    for thread in (None, "t"):
        lifecycle, cli = resolve_event_sources(tmp_path, thread)
        assert lifecycle == d / "t.jsonl"
        assert cli == d / "claude_code_events.jsonl"


def test_resolver_newest_lifecycle_though_hook_log_newer(tmp_path):
    d = _claude(tmp_path)
    old, new, hook = d / "old.jsonl", d / "new.jsonl", d / "claude_code_events.jsonl"
    for p in (old, new, hook):
        p.write_text("")
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    os.utime(hook, (3000, 3000))
    assert resolve_event_sources(tmp_path)[0] == new
    # reversed: the decisive file is the other one
    os.utime(old, (2500, 2500))
    assert resolve_event_sources(tmp_path)[0] == old


def test_resolver_named_thread_when_other_newer(tmp_path):
    d = _claude(tmp_path)
    older, newer = d / "older.jsonl", d / "newer.jsonl"
    older.write_text("")
    newer.write_text("")
    os.utime(older, (1000, 1000))
    os.utime(newer, (2000, 2000))
    assert resolve_event_sources(tmp_path, "older")[0] == older


def test_resolver_directory_candidate(tmp_path):
    d = _claude(tmp_path)
    f, sub = d / "file.jsonl", d / "dir.jsonl"
    f.write_text("")
    sub.mkdir()
    os.utime(f, (1000, 1000))
    os.utime(sub, (2000, 2000))
    assert resolve_event_sources(tmp_path)[0] == sub
    os.utime(f, (3000, 3000))
    assert resolve_event_sources(tmp_path)[0] == f


def test_resolver_hook_log_directory_is_not_candidate(tmp_path):
    d = _claude(tmp_path)
    (d / "claude_code_events.jsonl").mkdir()
    with pytest.raises(FileNotFoundError):
        resolve_event_sources(tmp_path)


# ----------------------------------------------------------------------------- (59) read_jsonl


def test_read_jsonl_missing_and_directory(tmp_path):
    assert read_jsonl(tmp_path / "nope.jsonl") == []
    with pytest.raises(OSError):
        read_jsonl(tmp_path)


def test_read_jsonl_skips_bad_lines(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text('{"a": 1}\nnot json\n[1, 2]\n"str"\n\n{"b": 2}\n', encoding="utf-8")
    assert read_jsonl(p) == [{"a": 1}, {"b": 2}]


def test_read_jsonl_undecodable_bytes(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_bytes(b'{"a": 1}\n\xff\xfe not json\n{"s": "ab\xffcd"}\n')
    records = read_jsonl(p)
    assert records == [{"a": 1}, {"s": "ab�cd"}]


def test_read_jsonl_deep_nesting(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text('{"a": 1}\n' + "[" * 200_000 + '\n{"b": 2}\n', encoding="utf-8")
    assert read_jsonl(p) == [{"a": 1}, {"b": 2}]


# ----------------------------------------------------------------------------- (60) file order


def test_orphan_end_yields_no_window():
    assert milestone_windows([end(1, 10, 10)]) == []


def test_late_end_discarded():
    windows = milestone_windows([start(1, 0), start(2, 10), end(2, 20, 10), end(1, 30, 30)])
    assert len(windows) == 2
    assert windows[0].index == 1
    assert windows[0].end == at(10)
    assert windows[0].status == "interrupted"
    assert windows[0].duration_s is None
    assert windows[1].index == 2
    assert windows[1].status == "complete"
    assert windows[1].duration_s == 10.0
    assert windows[1].end == at(20)


def test_end_with_other_index_does_not_close():
    windows = milestone_windows([start(1, 0), end(2, 10, 10)])
    assert windows[0].end is None


# ----------------------------------------------------------------------------- (61) bad timestamp


def test_unparseable_timestamp():
    bad = start(1, 0)
    bad["timestamp"] = "not-a-time"
    assert milestone_windows([bad]) == []
    missing = start(1, 0)
    del missing["timestamp"]
    assert milestone_windows([missing]) == []
    stray = use(10, "a")
    stray["timestamp"] = "not-a-time"
    row = roll([stray, use(20, "b")], close=60)
    assert row.tool_calls == 1


# ----------------------------------------------------------------------------- (62) messages


def test_error_messages(tmp_path):
    missing = tmp_path / "proj"
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(missing)
    assert str(exc.value) == f".claude directory not found: {missing / '.claude'}"

    d = _claude(tmp_path)
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path)
    assert str(exc.value) == f"No lifecycle candidate found in {d}"

    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, "t")
    assert str(exc.value) == f"Lifecycle file not found: {d / 't.jsonl'}"


def test_claude_regular_file_gives_first_message(tmp_path):
    (tmp_path / ".claude").write_text("x")
    for thread in (None, "t"):
        with pytest.raises(FileNotFoundError) as exc:
            resolve_event_sources(tmp_path, thread)
        assert str(exc.value) == f".claude directory not found: {tmp_path / '.claude'}"


# ----------------------------------------------------------------------------- (63) read-only


def _snapshot(root: Path):
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(root.rglob("*")) if p.is_file()
    }


def test_load_rollup_leaves_fixture_unchanged():
    before = _snapshot(FIXTURE)
    assert before
    load_rollup(FIXTURE)
    load_rollup(FIXTURE, "sample-thread", now=at(0))
    assert _snapshot(FIXTURE) == before


def test_load_rollup_with_thread_and_tmp_copy(tmp_path):
    shutil.copytree(FIXTURE, tmp_path / "p")
    rows = load_rollup(tmp_path / "p", thread="sample-thread")
    assert [r.index for r in rows] == [1, 2, 3]


# ----------------------------------------------------------------------------- (64) duration


@pytest.mark.parametrize("bad", ["12.5", True, None, [1]])
def test_non_numeric_duration_is_none(bad):
    rec = end(1, 10, 1)
    rec["duration_seconds"] = bad
    (window,) = milestone_windows([start(1, 0), rec])
    assert window.duration_s is None
    assert window.status == "complete"


def test_int_duration_becomes_float():
    (window,) = milestone_windows([start(1, 0), end(1, 10, 7)])
    assert window.duration_s == 7.0
    assert isinstance(window.duration_s, float)


# ----------------------------------------------------------------------------- phase times (1)-(6)


def test_case1_spans_and_union():
    events = [
        prompt(10, 1, "a"),
        stop(70, "a"),
        prompt(80, 1, "a", prompt="<task-notification>This invocation is Phase 1"),
        stop(90, "a"),
        prompt(120, 1, "b"),
        stop(150, "b"),
        prompt(180, 2, "c"),
        stop(225, "c"),
    ]
    row = roll(events, close=300)
    assert row.phase1_s == 110.0
    assert row.phase2_s == 45.0
    row = roll(events[:-2], close=300)
    assert row.phase2_s is None


def test_case1_result_after_last_stop_and_overlap():
    events = [
        prompt(10, 1, "a"),
        stop(70, "a"),
        stop(90, "a"),
        res(100, "q", "a"),
        prompt(120, 1, "b"),
        stop(150, "b"),
    ]
    assert roll(events, close=300).phase1_s == 120.0
    assert roll(events[:3] + events[4:], close=300).phase1_s == 110.0
    events = [prompt(0, 1, "a"), stop(50, "a"), prompt(30, 1, "b"), stop(80, "b")]
    assert roll(events, close=300).phase1_s == 80.0


def _case2_events():
    return [
        prompt(0, 1, "a"),
        use(10, "p1", ".venv/bin/pytest -q"),
        res(40, "p1"),
        use(20, "r1"),
        res(25, "r1"),
        use(50, "g1", "git status"),
        res(60, "g1"),
        use(70, "r2"),
        res(80, "r2"),
        use(75, "r3"),
        res(85, "r3"),
        stop(120, "a"),
        prompt(130, 2, "c"),
        use(140, "p2", "python -m pytest tests", sid="c"),
        res(170, "p2", "c"),
        use(172, "r4", sid="c"),
        res(175, "r4", "c"),
        stop(180, "c"),
    ]


def _check_case2(row):
    assert row.phase1_s == 120.0
    assert row.phase2_s == 50.0
    assert row.p1_llm_s == 65.0
    assert row.p1_test_s == 30.0
    assert row.p2_llm_s == 17.0
    assert row.p2_test_s == 30.0
    assert row.other_s == 43.0
    assert row.duration_s == 185.0
    assert (
        row.p1_llm_s + row.p1_test_s + row.p2_llm_s + row.p2_test_s + row.other_s == row.duration_s
    )


def test_case2_splits():
    _check_case2(roll(_case2_events(), close=185, duration=185))


def test_case2_phase3_stays_in_other():
    events = _case2_events() + [prompt(181, 3, "d"), stop(183, "d")]
    row = roll(events, close=185, duration=185)
    assert row.phases == 3
    _check_case2(row)


def test_case2_reverse_file_order():
    row = roll(list(reversed(_case2_events())), close=185, duration=185)
    _check_case2(row)


@pytest.mark.parametrize("tid", [..., 7])
def test_case3_missing_or_non_str_tool_use_id(tid):
    events = [
        prompt(0, 1),
        use(10, tid, ".venv/bin/pytest"),
        res(40, "x"),
        stop(60),
    ]
    row = roll(events, close=100, duration=100)
    assert row.phase1_s == 60.0
    assert row.p1_llm_s is None
    assert row.p1_test_s is None
    assert row.other_s is None


def test_case3_only_that_phase_none():
    events = [
        prompt(0, 1),
        use(10, ..., ".venv/bin/pytest"),
        stop(20),
        prompt(30, 2, "b"),
        use(35, "k", sid="b"),
        res(36, "k", "b"),
        stop(40, "b"),
    ]
    row = roll(events, close=100)
    assert row.p1_llm_s is None and row.p1_test_s is None
    assert row.p2_llm_s == 9.0 and row.p2_test_s == 0.0
    assert row.other_s is None


def test_case4_unanswered_ends_at_next_record():
    events = [prompt(0, 1), use(30, "u", "uv run pytest"), use(40, "r"), res(45, "r")]
    row = roll(events, close=100)
    assert row.phase1_s == 45.0
    assert row.p1_test_s == 10.0
    assert row.p1_llm_s == 30.0
    assert row.errors == 1


def test_case4_no_later_record_is_not_error():
    events = [prompt(0, 1, "a"), use(30, "u", "uv run pytest", sid="a"), prompt(35, 2, "b")]
    assert roll(events, close=100).errors == 0


def test_case4_no_session_id_is_not_error():
    events = [use(10, "a", sid=None), use(20, "b", sid=None)]
    row = roll(events, close=100)
    assert row.tool_calls == 2
    assert row.errors == 0
    events = [use(10, "a", session_id=None), use(20, "b", session_id=None)]
    assert roll(events, close=100).errors == 0


def test_case4_equal_timestamp_is_not_later():
    events = [prompt(0, 1), use(10, "u", "uv run pytest"), stop(10)]
    assert roll(events, close=100).errors == 0


def test_case4_call_ends_at_reads_result():
    events = [
        prompt(0, 1),
        use(10, "u", "uv run pytest"),
        use(10, "r"),
        res(12, "r"),
        stop(40),
    ]
    row = roll(events, close=100)
    assert row.p1_test_s == 2.0
    assert row.p1_llm_s == 38.0
    assert row.errors == 1


def test_case5_test_command_matching():
    def run(cmd, name="Bash", tool_input=...):
        rec = use(10, "u", cmd, name=name)
        if tool_input is not ...:
            rec["tool_input"] = tool_input
        rec["tool_name"] = name
        events = [prompt(0, 1), rec, res(20, "u"), stop(20)]
        return roll(events, close=100)

    for cmd in (".venv/bin/pytest -q tests/test_data.py", "python -m pytest"):
        row = run(cmd)
        assert row.p1_test_s == 10.0 and row.p1_llm_s == 10.0
    for cmd in (
        "ls .pytest_cache",
        "cat pytest.ini",
        "pip install pytest-timeout",
        "git diff",
    ):
        row = run(cmd)
        assert row.p1_test_s == 0.0 and row.p1_llm_s == 10.0, cmd
    row = run("pytest", name="Read")
    assert row.p1_test_s == 0.0 and row.p1_llm_s == 10.0
    for tool_input in (None, "ls"):
        row = run("x", tool_input=tool_input)
        assert row.p1_test_s == 0.0 and row.p1_llm_s == 10.0


def test_case6_session_phase_from_earliest_phase_prompt():
    events = [
        {"type": "user_prompt_submit", "timestamp": iso(0), "session_id": "a", "prompt": "hi"},
        prompt(15, 1, "a"),
        stop(70, "a"),
    ]
    assert roll(events, close=100).phase1_s == 55.0


def test_case6_prompt_without_session_opens_no_span():
    events = [prompt(0, 1, sid=None), stop(50, "a")]
    row = roll(events, close=100)
    assert row.phases == 1
    assert row.phase1_s is None


# ----------------------------------------------------------------------------- live row (7)-(12)


def _live_events(call_at=30):
    return [prompt(0, 1), use(call_at, "u", "uv run pytest")]


def test_case7_live_row():
    row = roll(_live_events(), now=50)
    assert row.p1_test_s == 20.0
    assert row.duration_s == 50.0
    assert row.p1_llm_s == 30.0
    assert row.other_s == 0.0
    assert row.activity == "P1 Test"
    row = roll(_live_events(), now=60)
    assert row.p1_test_s == 30.0 and row.duration_s == 60.0 and row.other_s == 0.0
    row = roll(_live_events(), now=None)
    assert row.phase1_s == 30.0
    assert row.p1_test_s == 0.0
    assert row.duration_s is None and row.other_s is None
    assert row.activity == ""


def test_case8_stale_boundary():
    base = roll(_live_events())
    row = roll(_live_events(), now=30 + STALE_AFTER_S + 1)
    assert row.activity == "(stale)"
    assert row == MilestoneRollup(**{**base.__dict__, "activity": "(stale)"})
    assert roll(_live_events(), now=30 + STALE_AFTER_S - 1).activity == "P1 Test"
    assert roll(_live_events(), now=30 + STALE_AFTER_S).activity == "P1 Test"


def test_case9_activity_names():
    assert roll([], now=5).activity == "Other"
    assert roll([prompt(0, 1)], now=5).activity == "P1 LLM"
    assert roll([prompt(0, 1), use(5, "r"), res(8, "r")], now=10).activity == "P1 LLM"
    assert roll([prompt(0, 1), use(5, "r")], now=10).activity == "Other"
    assert roll([prompt(0, 1), stop(5)], now=10).activity == "Other"
    assert roll([prompt(0, 1), stop(5), prompt(6, 2, "b")], now=10).activity == "P2 LLM"
    row = roll(
        [prompt(0, 1), stop(5), prompt(6, 2, "b"), use(7, "u", ".venv/bin/pytest -q", sid="b")],
        now=10,
    )
    assert row.activity == "P2 Test"
    typed = {"type": "user_prompt_submit", "timestamp": iso(2), "session_id": "a", "prompt": "yo"}
    assert roll([typed], now=10).activity == "Other"
    assert roll([prompt(2, 3, "d")], now=10).activity == "Other"


def test_case9_tie_order():
    prompt_later = [prompt(0, 1, "a"), stop(30, "a"), prompt(30, 2, "b")]
    row = roll(prompt_later, now=40)
    assert row.activity == "P2 LLM" and row.p2_llm_s == 10.0 and row.p1_llm_s == 30.0
    stop_later = [prompt(0, 1, "a"), prompt(30, 2, "b"), stop(30, "a")]
    row = roll(stop_later, now=40)
    assert row.activity == "Other" and row.p2_llm_s == 0.0 and row.p1_llm_s == 30.0


def test_case10_other_grows_between_phases():
    events = [prompt(0, 1), stop(20)]
    row = roll(events, now=30)
    assert row.other_s == 10.0 and row.p1_llm_s == 20.0
    row = roll(events, now=45)
    assert row.other_s == 25.0 and row.p1_llm_s == 20.0


def test_case10_complete_window_unchanged_by_now():
    lifecycle = [start(1, 0), end(1, 50, 50), start(2, 60)]
    events = [prompt(0, 1), stop(20), prompt(61, 1, "b")]
    without = build_rollup(lifecycle, events)
    withnow = build_rollup(lifecycle, events, at(100))
    assert without[0] == withnow[0]
    assert without[0].activity == ""
    assert withnow[1].activity == "P1 LLM"


def test_case11_exact_other():
    now = T0 + timedelta(seconds=50.061567)
    for call in (34.234786, 34.234788):
        events = [prompt(0, 1), use(0, "u", "uv run pytest")]
        events[1]["timestamp"] = (T0 + timedelta(seconds=call)).isoformat()
        row = build_rollup([start(1, 0)], events, now)[0]
        assert row.other_s == 0.0
        assert str(row.other_s) == "0.0"


def test_case12_now_before_latest_record():
    row = roll(_live_events(), now=25)
    assert row.duration_s == 30.0
    assert row.p1_llm_s == 30.0
    assert row.p1_test_s == 0.0
    assert row.other_s == 0.0


def test_naive_now_treated_as_utc():
    row = build_rollup([start(1, 0)], _live_events(), datetime(2026, 1, 1, 10, 0, 50))[0]
    assert row.duration_s == 50.0


# ----------------------------------------------------------------------------- misc


def test_data_module_has_single_open_and_no_write_calls():
    src = (Path(__file__).parent.parent / "delta_tui" / "data.py").read_text(encoding="utf-8")
    assert src.count("open(") == 1
    for banned in ("write_text", "write_bytes", "mkdir", "unlink", "rmdir", "os.remove", "rename"):
        assert banned not in src
    assert '"w"' not in src and '"a"' not in src


# ----------------------------------------------------------------------------- feed (M4)


def feed_of(events, lifecycle=None):
    return build_feed([start(1, 0)] if lifecycle is None else lifecycle, events)


def non_ms(feed):
    return [e for e in feed if e.kind not in ("milestone_start", "milestone_end")]


def shape(feed):
    return [(e.kind, e.label, e.is_error) for e in non_ms(feed)]


def tree_snapshot(root: Path):
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_feed_exports_and_follow_event_shape():  # (42)
    for name in ("FollowEvent", "attribute_milestone", "build_feed", "load_feed"):
        assert name in delta_tui.__all__ and hasattr(delta_tui, name)
    for screen in ("RollupScreen", "SelectionScreen", "FeedScreen"):
        assert screen not in delta_tui.__all__
    assert list(FollowEvent.__dataclass_fields__) == [
        "kind", "ts", "milestone", "label", "phase", "is_error",
    ]
    event = FollowEvent("tool", at(0), None)
    event.label = "x"
    event.is_error = True
    assert (event.label, event.phase, event.is_error) == ("x", None, True)


def test_build_feed_sample_run_and_load_feed_read_only():  # (30) (75)
    before = tree_snapshot(FIXTURE)
    feed = load_feed(FIXTURE)
    assert tree_snapshot(FIXTURE) == before
    assert [e.ts for e in feed] == sorted(e.ts for e in feed)
    errors = [e for e in feed if e.is_error]
    assert len(errors) == 1 and errors[0].kind == "tool" and errors[0].label == "Edit"
    assert errors[0].milestone == 1
    assert load_feed(FIXTURE, "sample-thread") == feed
    assert [e.kind for e in feed if e.kind.startswith("milestone")][:2] == [
        "milestone_start", "milestone_end",
    ]


def test_milestone_events_carry_own_index_and_status():
    feed = build_feed([start(1, 0), end(1, 10, status="failed"), start(2, 20)], [])
    assert [(e.kind, e.milestone, e.label) for e in feed] == [
        ("milestone_start", 1, ""), ("milestone_end", 1, "failed"), ("milestone_start", 2, ""),
    ]
    noend = dict(end(1, 10))
    del noend["status"]
    assert build_feed([start(1, 0), noend], [])[1].label == ""


def test_lifecycle_records_skipped():
    bad = [
        {"event_type": "MILESTONE_START", "milestone_index": 1},
        {"event_type": "MILESTONE_START", "timestamp": iso(0)},
        {"event_type": "MILESTONE_START", "milestone_index": 1, "timestamp": "not-a-time"},
    ]
    assert build_feed(bad, []) == []


def test_success_result_emits_no_tool():  # (31)
    assert shape(feed_of([use(1), res(2)])) == [("tool", "Read", False)]


WRITES = ["/b/tests/test_x.py", "/b/conftest.py"]


def bash(s, tid="t", **extra):
    return use(s, tid, cmd="make", **extra)


def test_writes_success_result():  # (31)
    feed = feed_of([bash(1, writes=WRITES), res(2)])
    assert shape(feed) == [("tool", "Bash", False), ("write", "test_x.py, conftest.py", False)]
    assert non_ms(feed)[1].ts == at(2)


def test_writes_error_result_order():  # (31)
    feed = feed_of([bash(1, writes=WRITES), res(2, is_error=True, tool_name="Bash")])
    assert shape(feed) == [
        ("tool", "Bash", False), ("tool", "Bash", True), ("write", "test_x.py, conftest.py", False),
    ]


def test_writes_without_result_or_writes():  # (31)
    assert shape(feed_of([bash(1, writes=WRITES)])) == [("tool", "Bash", False)]
    for extra in ({"writes": []}, {}, {"writes": "a.py"}, {"writes": {"a": "b.py"}}):
        assert shape(feed_of([bash(1, **extra), res(2)])) == [("tool", "Bash", False)]


def test_writes_two_results_one_write_at_first():  # (31)
    feed = feed_of([bash(1, writes=WRITES), res(3), res(2)])
    writes = [e for e in feed if e.kind == "write"]
    assert [w.ts for w in writes] == [at(2)]


@pytest.mark.parametrize(
    "writes,label",
    [
        ([7, "/b/x.py"], "x.py"),
        ([7], None),
        ([""], None),
        (["/"], None),
        (["", "/"], None),
        (["", "/b/x.py"], "x.py"),
    ],
)
def test_writes_edge_cases(writes, label):  # (31)
    got = [e.label for e in feed_of([bash(1, writes=writes), res(2)]) if e.kind == "write"]
    assert got == ([] if label is None else [label])


def test_phase_sequence_property():  # (32)
    events = [
        prompt(1, 1, "a"), use(2, "t1", sid="a"), stop(3, "a"),
        {"type": "user_prompt_submit", "timestamp": iso(4), "session_id": "a",
         "prompt": "<task-notification>done</task-notification>"},
        use(5, "t2", sid="a"), stop(6, "a"),
        prompt(7, 2, "b"), stop(8, "b"),
    ]
    assert [e.kind for e in non_ms(feed_of(events))] == [
        "prompt", "tool", "stop", "tool", "prompt", "stop",
    ]


def test_no_prompt_and_typed_prompt_emit_nothing_but_sessionless_stop():  # (33)
    events = [
        {"type": "user_prompt_submit", "timestamp": iso(1), "session_id": "x"},
        {"type": "user_prompt_submit", "timestamp": iso(2), "session_id": "x", "prompt": "hello"},
        stop(3, None),
    ]
    assert [e.kind for e in non_ms(feed_of(events))] == ["stop"]
    events[2]["session_id"] = None
    assert [e.kind for e in non_ms(feed_of(events))] == ["stop"]


def test_notice_between_prompt_and_stop():  # (34)
    notice = {"type": "user_prompt_submit", "timestamp": iso(2), "session_id": "a",
              "prompt": "<task-notification>x</task-notification>"}
    assert [e.kind for e in non_ms(feed_of([prompt(1, 1), notice, stop(3)]))] == ["prompt", "stop"]
    typed = {"type": "user_prompt_submit", "timestamp": iso(2), "session_id": "x", "prompt": "hi"}
    assert non_ms(feed_of([stop(1, "x"), typed, stop(3, "x")])) == []


def test_second_stop_and_stop_after_stop_emit_nothing():  # (34)
    got = feed_of([prompt(1, 1), stop(2), stop(3)])
    assert [e.kind for e in non_ms(got)] == ["prompt", "stop"]
    assert non_ms(got)[1].ts == at(2)
    again = feed_of([prompt(1, 1), stop(2), prompt(3, 2), stop(4)])
    assert [e.kind for e in non_ms(again)] == ["prompt", "stop", "prompt", "stop"]


def test_phase_values_across_sessions():  # (35)
    notice = {"type": "user_prompt_submit", "timestamp": iso(2), "session_id": "a",
              "prompt": "<task-notification>x</task-notification>"}
    noprompt = {"type": "user_prompt_submit", "timestamp": iso(5), "session_id": "d"}
    feed = feed_of([prompt(1, 1, "a"), notice, prompt(3, 1, "b"), prompt(4, 2, "c"), noprompt])
    assert [e.phase for e in feed if e.kind == "prompt"] == [1, 1, 2]


def interrupted():
    return [start(1, 0), start(2, 100), end(2, 200)]


def test_interrupted_attribution():  # (36)
    feed = build_feed(interrupted(), [use(50, "a"), use(150, "b"), use(100, "c")])
    tools = {e.ts: e for e in feed if e.kind == "tool"}
    assert tools[at(150)].milestone == 2
    assert tools[at(50)].milestone == 1
    assert tools[at(100)].milestone == 1
    starts = [e for e in feed if e.kind == "milestone_start"]
    assert [e.milestone for e in starts] == [1, 2]


def test_attribute_milestone_sorts_windows():  # (36)
    windows = milestone_windows(interrupted())
    assert attribute_milestone(at(100), windows) == 1
    assert attribute_milestone(at(100), list(reversed(windows))) == 1
    assert attribute_milestone(at(150), list(reversed(windows))) == 2
    assert attribute_milestone(at(-1), windows) is None
    assert attribute_milestone(at(201), windows) is None
    assert attribute_milestone(at(5000), [MilestoneWindow(3, at(0), None, "", None)]) == 3


def test_foreman_session_false_filtered():  # (37)
    records = [
        use(1, "t1", foreman_session=True),
        use(2, "t2", foreman_session=False),
        res(3, "t2", is_error=True, tool_name="X", foreman_session=False),
        prompt(4, 1, "x", foreman_session=False),
        stop(5, None, foreman_session=False),
    ]
    assert [e.kind for e in non_ms(feed_of(records))] == ["tool"]
    for record in records:
        del record["foreman_session"]
    assert [e.kind for e in non_ms(feed_of(records))] == ["tool", "tool", "tool", "prompt", "stop"]


@pytest.mark.parametrize("value", [None, 0, "false"])
def test_foreman_session_only_json_false_filters_feed(value):  # (37)
    assert len(non_ms(feed_of([use(1, foreman_session=value)]))) == 1


def test_unparseable_cli_timestamp_emits_nothing():  # (38)
    assert non_ms(feed_of([use(1, timestamp="not-a-time")])) == []


def test_tool_labels_use_tool_name_only():  # (74) (75)
    camel = {"type": "tool_use", "toolName": "Edit", "timestamp": iso(1)}
    named = {"type": "tool_use", "tool_name": "Edit", "timestamp": iso(2)}
    assert [e.label for e in non_ms(feed_of([camel, named]))] == ["", "Edit"]
    err = {"type": "tool_result", "toolName": "Edit", "is_error": True, "timestamp": iso(3)}
    err2 = {"type": "tool_result", "tool_name": "Edit", "is_error": True, "timestamp": iso(4)}
    got = non_ms(feed_of([err, err2]))
    assert [(e.label, e.is_error) for e in got] == [("", True), ("Edit", True)]


def test_rollup_counts_is_error_only():  # (76)
    rows = build_rollup([start(1, 0)], [use(1), res(2, isError=True)], at(3))
    assert rows[0].errors == 0
    rows = build_rollup([start(1, 0)], [use(1), res(2, is_error=True)], at(3))
    assert rows[0].errors == 1


def test_feed_cli_ties_keep_file_order_and_sort_by_ts():
    feed = feed_of([use(5, "b", name="Second"), use(5, "a", name="First"), use(1, "c", name="Early")])
    assert [e.label for e in non_ms(feed)] == ["Early", "Second", "First"]


def test_load_feed_missing_claude_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path)


def test_feed_code_is_read_only_and_watcher_free():  # (51)
    src = (Path(__file__).parent.parent / "delta_tui" / "data.py").read_text(encoding="utf-8")
    assert "watchdog" not in src and "inotify" not in src
