"""Tests of the read-only data layer. Numbers in names are the carried cases."""

import dataclasses
import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import delta_tui
from delta_tui.data import (
    NOTICE_PREFIX,
    PHASE_SENTENCE,
    STALE_AFTER_S,
    TEST_COMMAND,
    FollowEvent,
    MilestoneRollup,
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
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
ABSENT = object()
SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


# --- synthetic records ------------------------------------------------------


def stamp(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def start(index, seconds):
    return {
        "event_type": "MILESTONE_START",
        "milestone_index": index,
        "timestamp": stamp(seconds),
    }


def finish(index, seconds, status="complete", duration=ABSENT):
    record = {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "timestamp": stamp(seconds),
        "status": status,
        "duration_seconds": seconds if duration is ABSENT else duration,
    }
    return record


def hook(kind, seconds, session="a", **fields):
    record = {"type": kind, "timestamp": stamp(seconds), **fields}
    if session is not ABSENT:
        record["session_id"] = session
    return record


def says(phase):
    return f"# Context\n\nThis invocation is Phase {phase} (x) of the protocol."


def prompt(seconds, phase=1, session="a", text=None):
    return hook(
        "user_prompt_submit",
        seconds,
        session,
        prompt=says(phase) if text is None else text,
    )


def use(seconds, call_id, session="a", name="Read", tool_input=ABSENT, **fields):
    if call_id is not ABSENT:
        fields["tool_use_id"] = call_id
    if tool_input is not ABSENT:
        fields["tool_input"] = tool_input
    return hook("tool_use", seconds, session, tool_name=name, **fields)


def bash(seconds, call_id, command, session="a"):
    return use(seconds, call_id, session, "Bash", {"command": command})


def result(seconds, call_id, session="a", **fields):
    if call_id is not ABSENT:
        fields["tool_use_id"] = call_id
    return hook("tool_result", seconds, session, **fields)


def stop(seconds, session="a"):
    return hook("stop", seconds, session)


def one_row(events, now=None, end=None, duration=ABSENT):
    """The row of one window opened at 0 s; ``now`` is seconds after it."""
    lifecycle = [start(1, 0)]
    if end is not None:
        lifecycle.append(finish(1, end, duration=duration))
    clock = None if now is None else T0 + timedelta(seconds=now)
    (row,) = build_rollup(lifecycle, events, clock)
    return row


def splits(row):
    return (row.p1_llm_s, row.p1_test_s, row.p2_llm_s, row.p2_test_s)


# --- public API and shapes --------------------------------------------------


def test_public_names_are_exported():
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


def test_dataclass_fields_and_order():
    assert [f.name for f in dataclasses.fields(MilestoneWindow)] == [
        "index", "start", "end", "status", "duration_s",
    ]
    assert [f.name for f in dataclasses.fields(MilestoneRollup)] == [
        "index", "status", "duration_s", "tool_calls", "errors", "phases",
        "phase1_s", "phase2_s", "p1_llm_s", "p1_test_s", "p2_llm_s",
        "p2_test_s", "other_s", "activity",
    ]


def test_constants():
    assert NOTICE_PREFIX == "<task-notification>"
    assert PHASE_SENTENCE.pattern == r"This invocation is Phase (\d+)"
    assert TEST_COMMAND.pattern == r"\bpytest\b(?![.-])"
    assert STALE_AFTER_S == 600.0


# --- windows: (53), (60), (61), (64) ----------------------------------------


@pytest.mark.parametrize("later_index", [2, 1])
def test_53_interrupted_window(later_index):
    lifecycle = [start(1, 0), start(later_index, 60), finish(later_index, 70)]
    first, second = milestone_windows(lifecycle)
    assert (first.status, first.duration_s) == ("interrupted", None)
    assert first.end == second.start == T0 + timedelta(seconds=60)
    assert second.status == "complete"
    rows = build_rollup(lifecycle, [use(30, "x"), use(65, "y")])
    assert [row.tool_calls for row in rows] == [1, 1]


def test_53_open_window_and_sort_by_start():
    (window,) = milestone_windows([start(1, 0)])
    assert (window.end, window.status, window.duration_s) == (None, "", None)

    windows = milestone_windows(
        [start(2, 60), finish(2, 70), start(1, 0), finish(1, 10)]
    )
    assert [w.index for w in windows] == [1, 2]


def test_60_orphan_and_late_end():
    assert milestone_windows([finish(1, 10)]) == []
    windows = milestone_windows(
        [start(1, 0), start(2, 20), finish(2, 30), finish(1, 40)]
    )
    assert [w.index for w in windows] == [1, 2]
    assert windows[0].status == "interrupted"
    assert windows[0].end == T0 + timedelta(seconds=20)
    assert windows[0].duration_s is None
    assert (windows[1].status, windows[1].duration_s) == ("complete", 30.0)
    assert windows[1].end == T0 + timedelta(seconds=30)


def test_61_unparseable_timestamp_and_missing_keys():
    bad_time = {**start(1, 0), "timestamp": "not-a-time"}
    no_index = {"event_type": "MILESTONE_START", "timestamp": stamp(0)}
    no_time = {"event_type": "MILESTONE_START", "milestone_index": 1}
    for record in (bad_time, no_index, no_time):
        assert milestone_windows([record]) == []
    stamped_badly = {**use(5, "x"), "timestamp": "not-a-time"}
    assert one_row([stamped_badly]).tool_calls == 0
    assert one_row([use(5, "x")]).tool_calls == 1


@pytest.mark.parametrize(
    "value, expected",
    [("12.5", None), (True, None), (None, None), ([], None), (10**400, None), (7, 7.0)],
)
def test_64_end_duration(value, expected):
    (window,) = milestone_windows([start(1, 0), finish(1, 9, duration=value)])
    assert window.duration_s == expected
    assert type(window.duration_s) is type(expected)
    assert window.status == "complete"


@pytest.mark.parametrize("status", [ABSENT, None, 5, True, ["complete"]])
def test_64_end_status_that_is_not_a_string(status):
    record = finish(1, 9, status=status)
    if status is ABSENT:
        del record["status"]
    (window,) = milestone_windows([start(1, 0), record])
    assert window.status == ""
    assert window.end is not None


def test_64_infinite_duration_loads(tmp_path):
    claude = tmp_path / ".claude"
    claude.mkdir()
    (claude / "t.jsonl").write_text(
        json.dumps(start(1, 0))
        + '\n{"event_type": "MILESTONE_END", "milestone_index": 1, '
        + f'"timestamp": "{stamp(9)}", "duration_seconds": 1e400}}\n'
    )
    (row,) = load_rollup(tmp_path)
    assert row.duration_s == float("inf")


# --- counting: (54), (55), (76) ---------------------------------------------


def _session_x(mark):
    def tag(record, value):
        return {**record, "foreman_session": value} if mark else record

    return [
        tag(use(10, "one", "x"), True),
        tag(use(20, "two", "x"), False),
        tag(result(30, "two", "x", is_error=True), False),
        tag(prompt(40, 1, "x"), False),
    ]


def test_54_other_sessions_records_are_not_counted():
    row = one_row(_session_x(mark=True))
    assert (row.tool_calls, row.errors, row.phases) == (1, 0, 0)
    assert row.phase1_s is None

    row = one_row(_session_x(mark=False))
    assert (row.tool_calls, row.errors, row.phases) == (2, 2, 1)
    assert row.phase1_s == 0.0


def test_54_only_json_false_filters():
    events = [
        {**use(i, f"c{i}"), "foreman_session": value}
        for i, value in enumerate([None, 0, "false"])
    ]
    assert one_row(events).tool_calls == 3


def _at(kind, timestamp, **fields):
    return {"type": kind, "timestamp": timestamp, "session_id": "a", **fields}


def _minute_row(events):
    lifecycle = [start(1, 0), finish(1, 60)]
    (row,) = build_rollup(lifecycle, events)
    return row


def test_55_window_edges_are_inclusive():
    assert _minute_row([use(0, "x"), use(60, "y")]).tool_calls == 2
    assert _minute_row([use(-1, "x"), use(61, "y")]).tool_calls == 0


def test_55_what_counts():
    row = _minute_row([prompt(1), stop(2), result(3, "x", is_error=False)])
    assert (row.phases, row.tool_calls, row.errors) == (1, 0, 0)
    assert _minute_row([result(3, "x", isError=True)]).errors == 0
    assert _minute_row([result(3, "x", is_error=True)]).errors == 1


def test_55_offsets_are_honoured():
    inside = _at("tool_use", "2026-01-01T12:00:30+02:00")
    outside = _at("tool_use", "2026-01-01T10:00:30+02:00")
    assert _minute_row([inside]).tool_calls == 1
    assert _minute_row([outside]).tool_calls == 0

    record = {**start(1, 0), "timestamp": "2026-01-01T12:00:00+02:00"}
    (window,) = milestone_windows([record])
    assert window.start == T0
    assert window.start.utcoffset() == timedelta(hours=2)


def test_55_naive_timestamp_is_utc():
    record = {**start(1, 0), "timestamp": "2026-01-01T10:00:00"}
    (window,) = milestone_windows([record])
    assert window.start == T0
    assert window.start.utcoffset() == timedelta(0)


# --- phases: (56) -----------------------------------------------------------


def test_56_prompt_phase():
    for number in (1, 2, 3, 12):
        assert prompt_phase({"prompt": says(number)}) == number
    for event in (
        {"prompt": "<task-notification>done</task-notification>"},
        {"prompt": "<task-notification>This invocation is Phase 2"},
        {"prompt": "Phase 2 next"},
        {"prompt": "carry on"},
        {"prompt": None},
        {},
    ):
        assert prompt_phase(event) is None


def test_56_distinct_phases_are_counted():
    events = [
        prompt(1, 1, "a"),
        prompt(2, session="a", text="<task-notification> This invocation is Phase 2"),
        prompt(3, 1, "b"),
        prompt(4, 2, "c"),
        hook("user_prompt_submit", 5),
    ]
    assert one_row(events).phases == 2


# --- the fixture: (57), (63) ------------------------------------------------


def test_57_sample_run_rows():
    rows = load_rollup(FIXTURE)
    assert [dataclasses.astuple(row) for row in rows] == [
        (1, "complete", 42.5, 2, 2, 1, 0.0, None, 0.0, 0.0, None, None, 42.5, ""),
        (2, "complete", 63.0, 1, 1, 1, 0.0, None, 0.0, 0.0, None, None, 63.0, ""),
        (3, "", None, 1, 0, 0, None, None, None, None, None, None, None, ""),
    ]


def _snapshot(root):
    return {
        path.relative_to(root): (
            path.read_bytes() if path.is_file() else None,
            path.stat().st_mtime_ns,
        )
        for path in [root, *root.rglob("*")]
    }


def test_63_load_rollup_is_read_only():
    before = _snapshot(FIXTURE)
    load_rollup(FIXTURE)
    load_rollup(FIXTURE, "sample-thread", datetime.now(timezone.utc))
    assert _snapshot(FIXTURE) == before


# --- sources and reading: (58), (59), (62) ----------------------------------


def _claude(tmp_path, **files):
    """Make ``.claude`` with ``name.jsonl`` files of the given mtimes."""
    claude = tmp_path / ".claude"
    claude.mkdir()
    for name, mtime in files.items():
        path = claude / f"{name}.jsonl"
        path.write_text("")
        os.utime(path, (mtime, mtime))
    return claude


@pytest.mark.parametrize("older, newer", [("a", "z"), ("z", "a")])
def test_58_newest_lifecycle_stream(tmp_path, older, newer):
    claude = _claude(
        tmp_path, **{older: 100, newer: 200, "claude_code_events": 300}
    )
    hook_log = claude / "claude_code_events.jsonl"
    assert resolve_event_sources(tmp_path) == (claude / f"{newer}.jsonl", hook_log)
    assert resolve_event_sources(tmp_path, older) == (
        claude / f"{older}.jsonl",
        hook_log,
    )


def test_58_directory_is_a_candidate(tmp_path):
    claude = _claude(tmp_path, file=100)
    (claude / "dir.jsonl").mkdir()
    os.utime(claude / "dir.jsonl", (200, 200))
    assert resolve_event_sources(tmp_path)[0] == claude / "dir.jsonl"
    with pytest.raises(OSError):
        load_rollup(tmp_path)


@pytest.mark.parametrize("thread", [None, "t"])
def test_62_claude_dir_missing_or_a_file(tmp_path, thread):
    expected = f".claude directory not found: {tmp_path / '.claude'}"
    with pytest.raises(FileNotFoundError) as absent:
        resolve_event_sources(tmp_path, thread)
    assert str(absent.value) == expected

    (tmp_path / ".claude").write_text("")
    with pytest.raises(FileNotFoundError) as a_file:
        resolve_event_sources(tmp_path, thread)
    assert str(a_file.value) == expected


def test_62_missing_thread_and_no_candidate(tmp_path):
    claude = _claude(tmp_path, claude_code_events=100)
    with pytest.raises(FileNotFoundError) as named:
        resolve_event_sources(tmp_path, "t")
    assert str(named.value) == f"Lifecycle file not found: {claude / 't.jsonl'}"
    with pytest.raises(FileNotFoundError) as unnamed:
        resolve_event_sources(tmp_path)
    assert str(unnamed.value) == f"No lifecycle candidate found in {claude}"


def test_59_missing_file_and_directory(tmp_path):
    assert read_jsonl(tmp_path / "nothing.jsonl") == []
    with pytest.raises(OSError):
        read_jsonl(tmp_path)


def test_59_bad_lines_are_skipped(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_bytes(
        b'{"n": 1}\n'
        b"not json\n"
        b"\xff\xfe junk\n"
        b"[1, 2]\n"
        b'"text"\n'
        b"\n" + b"[" * 200_000 + b"\n"
        b'{"s": "a\xffb"}\n'
    )
    assert read_jsonl(path) == [{"n": 1}, {"s": "a�b"}]


# --- phase times: (1)-(6) ---------------------------------------------------


def _case_1():
    return [
        prompt(10, 1, "a"),
        stop(70),
        prompt(80, session="a", text="<task-notification>" + says(1)),
        stop(90),
        prompt(120, 1, "b"),
        stop(150, "b"),
    ]


def test_1_phase_spans_and_union():
    second = [prompt(180, 2, "c"), stop(225, "c")]
    row = one_row(_case_1() + second)
    assert (row.phase1_s, row.phase2_s) == (110.0, 45.0)
    assert one_row(_case_1()).phase2_s is None
    assert one_row(_case_1() + [result(100, "x")]).phase1_s == 120.0
    overlap = [prompt(0, 1, "a"), stop(50), prompt(30, 1, "b"), stop(80, "b")]
    assert one_row(overlap).phase1_s == 80.0


def _case_2():
    return [
        prompt(0, 1, "a"),
        bash(10, "t1", ".venv/bin/pytest -q"),
        use(20, "r1"),
        result(25, "r1"),
        result(40, "t1"),
        bash(50, "g", "git status"),
        result(60, "g"),
        use(70, "r2"),
        use(75, "r3"),
        result(80, "r2"),
        result(85, "r3"),
        stop(120),
        prompt(130, 2, "c"),
        bash(140, "t2", "python -m pytest tests", "c"),
        result(170, "t2", "c"),
        use(172, "r4", "c"),
        result(175, "r4", "c"),
        stop(180, "c"),
    ]


def _check_case_2(row, phases):
    assert row.phases == phases
    assert (row.phase1_s, row.phase2_s) == (120.0, 50.0)
    assert splits(row) == (65.0, 30.0, 17.0, 30.0)
    assert row.other_s == 43.0
    assert sum(splits(row)) + row.other_s == row.duration_s


def test_2_merged_split():
    _check_case_2(one_row(_case_2(), end=185, duration=185), 2)
    third = [prompt(181, 3, "d"), stop(183, "d")]
    _check_case_2(one_row(_case_2() + third, end=185, duration=185), 3)
    _check_case_2(one_row(_case_2()[::-1], end=185, duration=185), 2)


@pytest.mark.parametrize("call_id", [ABSENT, 7])
def test_3_no_usable_tool_use_id(call_id):
    events = [
        prompt(0),
        bash(10, call_id, "pytest"),
        result(40, call_id),
        stop(60),
    ]
    row = one_row(events, end=60)
    assert row.phase1_s == 60.0
    assert (row.p1_llm_s, row.p1_test_s, row.other_s) == (None, None, None)


def test_3_unsplittable_phase_leaves_the_other_split():
    events = [
        prompt(0),
        use(10, ABSENT),
        stop(20),
        prompt(30, 2, "b"),
        stop(40, "b"),
    ]
    row = one_row(events, end=50)
    assert splits(row) == (None, None, 10.0, 0.0)
    assert row.other_s is None


def test_4_call_with_no_result_ends_at_next_record():
    events = [
        prompt(0),
        bash(30, "t", "uv run pytest"),
        use(40, "r"),
        result(45, "r"),
    ]
    row = one_row(events)
    assert (row.phase1_s, row.p1_test_s, row.p1_llm_s) == (45.0, 10.0, 30.0)
    assert row.errors == 1


def test_4_unanswered_but_latest_is_no_error():
    events = [prompt(0), bash(30, "t", "uv run pytest"), prompt(35, 2, "b")]
    assert one_row(events).errors == 0


@pytest.mark.parametrize("session", [ABSENT, None])
def test_4_call_without_session_is_no_error(session):
    row = one_row([use(10, "x", session), use(20, "y", session)])
    assert (row.tool_calls, row.errors) == (2, 0)


def test_4_equal_timestamp_is_not_later():
    events = [prompt(0), bash(10, "t", "uv run pytest"), stop(10)]
    assert one_row(events).errors == 0

    events = [
        prompt(0),
        bash(10, "t", "uv run pytest"),
        use(10, "r"),
        result(12, "r"),
        stop(40),
    ]
    row = one_row(events)
    assert (row.p1_test_s, row.p1_llm_s, row.errors) == (2.0, 38.0, 1)


@pytest.mark.parametrize(
    "name, tool_input, test_s",
    [
        ("Bash", {"command": ".venv/bin/pytest -q tests/test_data.py"}, 10.0),
        ("Bash", {"command": "python -m pytest"}, 10.0),
        ("Bash", {"command": "ls .pytest_cache"}, 0.0),
        ("Bash", {"command": "cat pytest.ini"}, 0.0),
        ("Bash", {"command": "pip install pytest-timeout"}, 0.0),
        ("Bash", {"command": "git diff"}, 0.0),
        ("Read", {"command": "pytest"}, 0.0),
        ("Bash", None, 0.0),
        ("Bash", "ls", 0.0),
        ("Bash", {}, 0.0),
    ],
)
def test_5_what_is_a_test_run(name, tool_input, test_s):
    events = [
        prompt(0),
        use(10, "c", name=name, tool_input=tool_input),
        result(20, "c"),
        stop(30),
    ]
    row = one_row(events)
    assert row.p1_test_s == test_s
    assert row.p1_llm_s == 20.0  # the call is tool time either way


def test_6_which_prompt_names_a_session():
    events = [prompt(0, session="a", text="hello"), prompt(15), stop(70)]
    assert one_row(events).phase1_s == 55.0

    row = one_row([prompt(0, 1), prompt(20, 2), stop(50)])
    assert (row.phase1_s, row.phase2_s) == (50.0, None)

    row = one_row([prompt(0, 1, ABSENT), stop(50)])
    assert (row.phases, row.phase1_s) == (1, None)


# --- the open row on the clock: (7)-(12) ------------------------------------


def _case_7(at=30):
    return [prompt(0), bash(at, "t", "uv run pytest")]


@pytest.mark.parametrize("now, test_s", [(50, 20.0), (60, 30.0)])
def test_7_running_test_call(now, test_s):
    row = one_row(_case_7(), now=now)
    assert (row.p1_test_s, row.duration_s, row.p1_llm_s) == (test_s, now, 30.0)
    assert row.other_s == 0.0
    assert row.activity == "P1 Test"


def test_7_without_a_clock():
    row = one_row(_case_7())
    assert (row.phase1_s, row.p1_test_s) == (30.0, 0.0)
    assert (row.duration_s, row.other_s, row.activity) == (None, None, "")


def test_7_later_record_ends_the_call():
    row = one_row(_case_7() + [use(40, "r"), result(45, "r")], now=60)
    assert (row.p1_test_s, row.p1_llm_s, row.other_s) == (10.0, 45.0, 5.0)
    assert (row.activity, row.errors) == ("P1 LLM", 1)


def test_8_stale():
    stale = one_row(_case_7(), now=631)
    assert stale == dataclasses.replace(one_row(_case_7()), activity="(stale)")
    for now in (629, 630):
        assert one_row(_case_7(), now=now).activity == "P1 Test"
    assert one_row([], now=601).activity == "(stale)"
    assert one_row([], now=600).activity == "Other"


@pytest.mark.parametrize(
    "events, activity",
    [
        ([], "Other"),
        ([prompt(0)], "P1 LLM"),
        ([prompt(0), use(1, "r"), result(2, "r")], "P1 LLM"),
        (_case_7(), "P1 Test"),
        ([prompt(0), use(1, "r")], "Other"),
        ([prompt(0), stop(1)], "Other"),
        ([prompt(0), stop(1), prompt(2, 2, "b")], "P2 LLM"),
        ([prompt(0, 2), bash(1, "t", ".venv/bin/pytest -q")], "P2 Test"),
        ([prompt(0, text="Phase 2 next")], "Other"),
        ([prompt(0, 3)], "Other"),
    ],
)
def test_9_activity_names(events, activity):
    assert one_row(events, now=10).activity == activity


def test_9_equal_timestamps_last_in_file_is_latest():
    head = [prompt(0)]
    done = stop(30)
    second = prompt(30, 2, "b")

    row = one_row(head + [done, second], now=40)
    assert (row.activity, row.p2_llm_s, row.p1_llm_s) == ("P2 LLM", 10.0, 30.0)

    row = one_row(head + [second, done], now=40)
    assert (row.activity, row.p2_llm_s, row.p1_llm_s) == ("Other", 0.0, 30.0)


@pytest.mark.parametrize("now, other", [(30, 10.0), (45, 25.0)])
def test_10_time_between_phases_is_other(now, other):
    row = one_row([prompt(0), stop(20)], now=now)
    assert (row.other_s, row.p1_llm_s) == (other, 20.0)


def test_10_closed_window_ignores_the_clock():
    lifecycle = [start(1, 0), finish(1, 30), start(2, 40)]
    events = [prompt(0), stop(20), prompt(45, 1, "b")]
    without = build_rollup(lifecycle, events)
    with_now = build_rollup(lifecycle, events, T0 + timedelta(seconds=50))
    assert with_now[0] == without[0]
    assert with_now[1] != without[1]


@pytest.mark.parametrize("at", [34.234786, 34.234788])
def test_11_parts_add_up_exactly(at):
    row = one_row(_case_7(at), now=50.061567)
    assert row.other_s == 0.0
    assert min(row.duration_s, row.p1_llm_s, row.p1_test_s) >= 0


def test_12_clock_before_the_latest_record():
    row = one_row(_case_7(), now=25)
    assert (row.duration_s, row.p1_llm_s) == (30.0, 30.0)
    assert (row.p1_test_s, row.other_s) == (0.0, 0.0)


# --- project discovery: (13)-(20) -------------------------------------------


def _root_copy(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


def _stream(project_dir, name="thread", records=(), mtime=None):
    """Append ``records`` to a project's stream, optionally dating the file."""
    path = project_dir / ".claude" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _summaries(projects):
    return {
        info.name: (info.milestones, info.latest_status) for info in projects
    }


def test_13_sample_root_projects():
    assert "ProjectInfo" in delta_tui.__all__
    assert "list_projects" in delta_tui.__all__
    assert delta_tui.ProjectInfo is ProjectInfo
    assert delta_tui.list_projects is list_projects
    assert [f.name for f in dataclasses.fields(ProjectInfo)] == [
        "name", "path", "milestones", "latest_status", "modified",
    ]
    before = _snapshot(SAMPLE_ROOT)
    projects = list_projects(SAMPLE_ROOT)
    assert len(projects) == 2
    assert _summaries(projects) == {"alpha": (2, "complete"), "beta": (1, "")}
    for info in projects:
        assert info.path == SAMPLE_ROOT / info.name
    assert _snapshot(SAMPLE_ROOT) == before


def test_13_plain_files_are_ignored(tmp_path):
    root = _root_copy(tmp_path)
    (root / "plain.txt").write_text("not a project")
    (root / "filed").mkdir()
    (root / "filed" / ".claude").write_text("a file, not a directory")
    before = _snapshot(root)
    assert sorted(info.name for info in list_projects(root)) == ["alpha", "beta"]
    assert _snapshot(root) == before


@pytest.mark.parametrize("older, newer", [("alpha", "beta"), ("beta", "alpha")])
def test_14_newest_first(tmp_path, older, newer):
    root = _root_copy(tmp_path)
    for name, mtime in ((older, 100), (newer, 200)):
        for path in (root / name / ".claude").glob("*.jsonl"):
            os.utime(path, (mtime, mtime))
    projects = list_projects(root)
    assert [info.name for info in projects] == [newer, older]
    assert [info.modified for info in projects] == [200.0, 100.0]


def test_15_subdirectory_that_cannot_be_statted_is_skipped(tmp_path):
    root = _root_copy(tmp_path)
    locked = root / "locked"
    _stream(locked)
    locked.chmod(0o000)
    try:
        projects = list_projects(root)
    finally:
        locked.chmod(0o755)
    assert sorted(info.name for info in projects) == ["alpha", "beta"]


def test_16_ties_by_name(tmp_path, monkeypatch):
    for name in ("zeta", "beta", "alpha", "gamma"):
        _stream(tmp_path / name, mtime=100)
    # The file system may list by name already; hand the entries out reversed.
    entries = sorted(tmp_path.iterdir(), reverse=True)
    monkeypatch.setattr(Path, "iterdir", lambda self: iter(entries))
    assert [info.name for info in list_projects(tmp_path)] == [
        "alpha", "beta", "gamma", "zeta",
    ]


@pytest.mark.parametrize("newest", ["a", "claude_code_events", "z"])
def test_17_modified_is_the_newest_stream(tmp_path, newest):
    for name in ("a", "claude_code_events", "z"):
        _stream(tmp_path / "p", name, mtime=200 if name == newest else 100)
    (info,) = list_projects(tmp_path)
    assert info.modified == 200.0


def test_18_no_stream_sorts_last(tmp_path):
    (tmp_path / "aaa" / ".claude").mkdir(parents=True)
    _stream(tmp_path / "zzz", records=[start(1, 0)], mtime=100)
    first, last = list_projects(tmp_path)
    assert first.name == "zzz"
    assert (last.name, last.modified, last.milestones, last.latest_status) == (
        "aaa", 0.0, 0, "",
    )


def test_19_unreadable_lifecycle_degrades_only_that_project(tmp_path):
    root = _root_copy(tmp_path)
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    assert _summaries(list_projects(root)) == {
        "alpha": (2, "complete"),
        "beta": (1, ""),
        "gamma": (0, ""),
    }


def test_19_stream_that_cannot_be_statted_degrades_the_project(tmp_path):
    root = _root_copy(tmp_path)
    claude = root / "gamma" / ".claude"
    _stream(root / "gamma", records=[start(1, 0)])
    claude.chmod(0o600)  # its names list, but nothing in it can be statted
    try:
        projects = list_projects(root)
    finally:
        claude.chmod(0o755)
    assert _summaries(projects) == {
        "alpha": (2, "complete"),
        "beta": (1, ""),
        "gamma": (0, ""),
    }
    assert projects[-1].name == "gamma"
    assert projects[-1].modified == 0.0


def test_19_dangling_stream_degrades_but_keeps_the_date(tmp_path):
    _stream(tmp_path / "p", records=[start(1, 0)], mtime=100)
    (tmp_path / "p" / ".claude" / "gone.jsonl").symlink_to(tmp_path / "nowhere")
    (info,) = list_projects(tmp_path)
    assert (info.milestones, info.latest_status, info.modified) == (0, "", 100.0)


def test_20_latest_status_is_the_last_windows(tmp_path):
    _stream(tmp_path / "p", records=[start(1, 0), start(2, 5)])
    (info,) = list_projects(tmp_path)
    assert (info.milestones, info.latest_status) == (2, "")
    _stream(tmp_path / "p", records=[finish(2, 9)])
    (info,) = list_projects(tmp_path)
    assert (info.milestones, info.latest_status) == (2, "complete")


def test_64_infinite_duration_lists(tmp_path):
    path = _stream(tmp_path / "p", records=[start(1, 0)])
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(
            '{"event_type": "MILESTONE_END", "milestone_index": 1, '
            f'"timestamp": "{stamp(9)}", "status": "complete", '
            '"duration_seconds": 1e400}\n'
        )
    assert _summaries(list_projects(tmp_path)) == {"p": (1, "complete")}


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_root_that_cannot_be_listed_raises(tmp_path, kind):
    root = tmp_path / "root"
    if kind == "file":
        root.write_text("")
    with pytest.raises(OSError):
        list_projects(root)


# --- the feed: (30)-(38), (42), (74)-(76) -----------------------------------


def _kinds(events):
    """The non-milestone events' kinds, in order."""
    return [e.kind for e in events if not e.kind.startswith("milestone")]


def _window_feed(events):
    return build_feed([start(1, 0)], events)


def _cli_only(events):
    return [e for e in _window_feed(events) if not e.kind.startswith("milestone")]


def test_prior_exports_are_kept():
    for name in (
        "MilestoneWindow",
        "MilestoneRollup",
        "read_jsonl",
        "resolve_event_sources",
        "milestone_windows",
        "prompt_phase",
        "build_rollup",
        "load_rollup",
        "ProjectInfo",
        "list_projects",
        "FollowEvent",
        "attribute_milestone",
        "build_feed",
        "load_feed",
    ):
        assert name in delta_tui.__all__
        assert hasattr(delta_tui, name)


def test_30_sample_run_feed_is_ordered_and_read_only():
    claude = FIXTURE / ".claude"
    before = _snapshot(FIXTURE)
    events = build_feed(
        read_jsonl(claude / "sample-thread.jsonl"),
        read_jsonl(claude / "claude_code_events.jsonl"),
    )
    assert load_feed(FIXTURE) == events
    assert _snapshot(FIXTURE) == before
    assert [e.ts for e in events] == sorted(e.ts for e in events)
    (error,) = [e for e in events if e.is_error]
    assert (error.kind, error.label, error.milestone) == ("tool", "Edit", 1)
    ends = [(e.milestone, e.label) for e in events if e.kind == "milestone_end"]
    assert ends == [(1, "complete"), (2, "complete")]


@pytest.mark.parametrize("newest", ["t1", "t2"])
def test_30_load_feed_reads_the_named_thread(tmp_path, newest):
    _stream(tmp_path, "t1", [start(1, 0)], mtime=100)
    _stream(tmp_path, "t2", [start(2, 10), finish(2, 20)], mtime=100)
    os.utime(tmp_path / ".claude" / f"{newest}.jsonl", (200, 200))
    assert {e.milestone for e in load_feed(tmp_path, "t1")} == {1}
    assert {e.milestone for e in load_feed(tmp_path, "t2")} == {2}
    assert {e.milestone for e in load_feed(tmp_path)} == {int(newest[1])}


_WRITES = ["/b/tests/test_x.py", "/b/conftest.py"]


def _writing_call(writes=_WRITES):
    fields = {} if writes is ABSENT else {"writes": writes}
    return use(1, "w", name="Bash", **fields)


def _answer(seconds=2, call_id="w", **fields):
    return result(seconds, call_id, tool_name="Bash", **fields)


def _shape(events):
    return [(e.kind, e.label, e.is_error) for e in events]


def test_31_write_follows_its_result():
    call, write = ("tool", "Bash", False), ("write", "test_x.py, conftest.py", False)
    events = _cli_only([_writing_call(), _answer()])
    assert _shape(events) == [call, write]
    assert events[1].ts == T0 + timedelta(seconds=2)
    assert events[1].milestone == 1

    events = _cli_only([_writing_call(), _answer(is_error=True)])
    assert _shape(events) == [call, ("tool", "Bash", True), write]

    assert _shape(_cli_only([_writing_call()])) == [call]
    assert _shape(_cli_only([_writing_call(), _answer(call_id="other")])) == [call]

    events = _cli_only([_writing_call(), _answer(3), _answer(2)])
    assert _shape(events) == [call, write]
    assert events[1].ts == T0 + timedelta(seconds=2)


@pytest.mark.parametrize(
    "writes, label",
    [
        ([], None),
        (ABSENT, None),
        ("/b/x.py", None),
        ([7], None),
        ([""], None),
        (["/"], None),
        (["", "/"], None),
        ([7, "/b/x.py"], "x.py"),
        (["", "/b/x.py"], "x.py"),
    ],
)
def test_31_which_paths_name_a_write(writes, label):
    events = _cli_only([_writing_call(writes), _answer()])
    labels = [e.label for e in events if e.kind == "write"]
    assert labels == ([] if label is None else [label])


def test_32_phase_sessions_feed():
    events = _cli_only(
        [
            prompt(1, 1, "a"),
            use(2, "x", "a"),
            stop(3, "a"),
            prompt(4, session="a", text="<task-notification>" + says(1)),
            use(5, "y", "a"),
            stop(6, "a"),
            prompt(7, 2, "b"),
            stop(8, "b"),
        ]
    )
    assert _kinds(events) == ["prompt", "tool", "stop", "tool", "prompt", "stop"]
    assert [e.phase for e in events if e.kind == "prompt"] == [1, 2]


def test_33_unnamed_prompts_emit_nothing():
    events = _cli_only(
        [
            hook("user_prompt_submit", 1),
            prompt(2, text="carry on"),
            hook("stop", 3, ABSENT),
        ]
    )
    assert _kinds(events) == ["stop"]


def test_34_which_stops_are_emitted():
    events = [
        prompt(1, 1, "a"),
        prompt(2, session="a", text="<task-notification>done"),
        stop(3, "a"),
    ]
    assert _kinds(_cli_only(events)) == ["prompt", "stop"]
    noise = [stop(4, "x"), prompt(5, session="x", text="hi"), stop(6, "x")]
    assert _kinds(_cli_only(events + noise)) == ["prompt", "stop"]

    events = _cli_only([stop(1), prompt(2), stop(3)])
    assert [(e.kind, e.ts.second) for e in events] == [("prompt", 2), ("stop", 3)]

    events = _cli_only([prompt(1), stop(2), prompt(3, 2), stop(4)])
    assert _kinds(events) == ["prompt", "stop", "prompt", "stop"]

    assert _kinds(_cli_only([stop(2), prompt(1)])) == ["prompt", "stop"]


def test_35_phase_values_across_retries():
    events = _cli_only(
        [
            prompt(1, 1, "a"),
            prompt(2, session="a", text="<task-notification>" + says(1)),
            prompt(3, 1, "b"),
            prompt(4, 2, "c"),
            hook("user_prompt_submit", 5),
        ]
    )
    assert [e.phase for e in events] == [1, 1, 2]


def test_36_interrupted_windows_attribution():
    lifecycle = [start(1, 0), start(2, 20), finish(2, 40)]
    events = build_feed(lifecycle, [use(5, "x"), use(30, "y"), use(20, "z")])
    tools = {e.ts.second: e.milestone for e in events if e.kind == "tool"}
    assert tools == {5: 1, 20: 1, 30: 2}
    starts = [e.milestone for e in events if e.kind == "milestone_start"]
    assert starts == [1, 2]
    windows = milestone_windows(lifecycle)
    boundary = T0 + timedelta(seconds=20)
    assert attribute_milestone(boundary, windows[::-1]) == 1
    assert attribute_milestone(T0 - timedelta(seconds=1), windows) is None
    assert attribute_milestone(T0 + timedelta(seconds=41), windows) is None
    open_window = milestone_windows([start(3, 0)])
    assert attribute_milestone(T0 + timedelta(days=1), open_window) == 3


def test_36_lifecycle_comes_first_at_equal_times():
    events = build_feed([start(1, 0)], [use(0, "x")])
    assert [e.kind for e in events] == ["milestone_start", "tool"]


def _marked_records():
    return [
        {**use(1, "one", "a"), "foreman_session": True},
        {**use(2, "two", "a"), "foreman_session": False},
        {**result(3, "two", "a", is_error=True), "foreman_session": False},
        {**prompt(4, 1, "x"), "foreman_session": False},
        {**hook("stop", 5, ABSENT), "foreman_session": False},
    ]


def test_37_foreman_session_false_is_dropped():
    events = _cli_only(_marked_records())
    assert [(e.kind, e.ts.second) for e in events] == [("tool", 1)]

    unmarked = _marked_records()
    for record in unmarked:
        del record["foreman_session"]
    assert _kinds(_cli_only(unmarked)) == ["tool", "tool", "tool", "prompt", "stop"]


@pytest.mark.parametrize("value", [None, 0, "false"])
def test_37_only_json_false_is_dropped(value):
    assert len(_cli_only([{**use(1, "x"), "foreman_session": value}])) == 1


def test_38_unparseable_time_gives_no_event():
    bad = {**use(1, "x"), "timestamp": "not-a-time"}
    assert _cli_only([bad]) == []
    assert len(_cli_only([use(1, "x")])) == 1


def test_74_tool_use_label_is_tool_name():
    camel = hook("tool_use", 2, toolName="Camel")
    events = _cli_only([use(1, "x", name="Grep"), camel])
    assert [e.label for e in events] == ["Grep", ""]


def test_75_error_result_field_names():
    events = _cli_only(
        [
            result(1, "x", tool_name="Edit", is_error=True),
            result(2, "y", toolName="Camel", is_error=True),
            result(3, "z", tool_name="Edit", isError=True),
        ]
    )
    assert _shape(events) == [("tool", "Edit", True), ("tool", "", True)]


def test_76_rollup_errors_need_is_error():
    assert one_row([result(1, "x", isError=True)]).errors == 0
    assert one_row([result(1, "x", is_error=True)]).errors == 1


def test_42_follow_event_shape():
    assert [f.name for f in dataclasses.fields(FollowEvent)] == [
        "kind", "ts", "milestone", "label", "phase", "is_error",
    ]
    event = FollowEvent("stop", T0, None)
    assert (event.label, event.phase, event.is_error) == ("", None, False)
    event.label = "changed"
    assert event.label == "changed"
