"""Tests of the read-only data layer."""

import dataclasses
import inspect
import json
import os
import shutil
import typing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import delta_tui
from delta_tui.data import (
    FollowEvent,
    ProjectInfo,
    attribute_milestone,
    build_feed,
    load_feed,
    list_projects,
    STALE_AFTER_S,
    MilestoneRollup,
    MilestoneWindow,
    build_rollup,
    load_rollup,
    milestone_windows,
    prompt_phase,
    read_declarations,
    read_jsonl,
    resolve_event_sources,
)

SAMPLE_RUN = Path(__file__).parent / "fixtures" / "sample_run"
DATA_SOURCE = Path(__file__).parent.parent / "delta_tui" / "data.py"
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
SPLITS = ("p1_llm_s", "p1_test_s", "p2_llm_s", "p2_test_s")


# -- record builders: times are seconds from T0 -------------------------------


def at(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat()


def start(seconds, index=1):
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": at(seconds)}


def end(seconds, index=1, status="complete", duration=None):
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "timestamp": at(seconds),
        "status": status,
        "duration_seconds": duration,
    }


def rec(kind, seconds, session="a", **extra):
    record = {"type": kind, "timestamp": at(seconds), **extra}
    if session is not None:
        record["session_id"] = session
    return record


def prompt(seconds, phase=1, session="a", text=None):
    text = f"This invocation is Phase {phase}" if text is None else text
    return rec("user_prompt_submit", seconds, session, prompt=text)


def stop(seconds, session="a"):
    return rec("stop", seconds, session)


def use(seconds, call_id=None, session="a", name="Read", **extra):
    if call_id is not None:
        extra["tool_use_id"] = call_id
    return rec("tool_use", seconds, session, tool_name=name, **extra)


def bash(seconds, command, call_id, session="a"):
    return use(seconds, call_id, session, "Bash", tool_input={"command": command})


def result(seconds, call_id, session="a", **extra):
    return rec("tool_result", seconds, session, tool_use_id=call_id, **extra)


def call(begin, finish, call_id, session="a", command=None):
    """A `tool_use` at `begin` and its result at `finish`."""
    if command is None:
        first = use(begin, call_id, session)
    else:
        first = bash(begin, command, call_id, session)
    return [first, result(finish, call_id, session)]


def closed_row(events, length=1000):
    [row] = build_rollup([start(0), end(length, duration=length)], events)
    return row


def live_row(events, now):
    [row] = build_rollup([start(0)], events, T0 + timedelta(seconds=now))
    return row


def clock_free_row(events):
    [row] = build_rollup([start(0)], events)
    return row


def splits(row):
    return tuple(getattr(row, name) for name in SPLITS)


def write_lines(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


# -- exports and source -------------------------------------------------------


def test_package_exports_the_data_layer():
    names = {
        "MilestoneWindow",
        "MilestoneRollup",
        "read_jsonl",
        "resolve_event_sources",
        "milestone_windows",
        "prompt_phase",
        "read_declarations",
        "build_rollup",
        "load_rollup",
    }
    assert names <= set(delta_tui.__all__)
    for name in names:
        assert hasattr(delta_tui, name)


def test_dataclass_field_order():
    assert [f.name for f in dataclasses.fields(MilestoneWindow)][:5] == [
        "index", "start", "end", "status", "duration_s",
    ]
    assert [f.name for f in dataclasses.fields(MilestoneRollup)][:15] == [
        "index", "status", "duration_s", "tool_calls", "errors", "phases",
        "phase1_s", "phase2_s", "p1_llm_s", "p1_test_s", "p2_llm_s", "p2_test_s",
        "other_s", "activity", "declarations",
    ]


def test_source_has_one_open_and_no_write_call():
    source = DATA_SOURCE.read_text(encoding="utf-8")
    assert source.count("open(") == 1
    for banned in (
        "write_text", "write_bytes", ".write(", "mkdir", "unlink", "rmdir",
        "os.remove", "rename", "shutil", "touch(", '"w"', '"a"', "'w'", "'a'",
    ):
        assert banned not in source


def test_load_rollup_leaves_fixtures_unchanged():
    def snapshot():
        return {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(SAMPLE_RUN.rglob("*"))
            if path.is_file()
        }

    before = snapshot()
    assert before
    load_rollup(SAMPLE_RUN)
    assert snapshot() == before


# -- windows ------------------------------------------------------------------


def test_fixture_windows_pair_and_leave_the_last_open():
    lifecycle, _ = resolve_event_sources(SAMPLE_RUN)
    windows = milestone_windows(read_jsonl(lifecycle))
    assert [w.index for w in windows] == [1, 2, 3]
    assert [w.status for w in windows] == ["complete", "complete", ""]
    assert windows[0].end is not None
    assert windows[2].end is None
    assert windows[2].duration_s is None


@pytest.mark.parametrize("later_index", [2, 1])
def test_a_later_start_interrupts_the_open_window(later_index):
    lifecycle = [start(0, 1), start(20, later_index), end(40, later_index)]
    events = [use(10, "x1"), use(30, "x2")]
    first, second = milestone_windows(lifecycle)
    assert (first.status, first.duration_s) == ("interrupted", None)
    assert first.end == second.start
    assert second.status == "complete"
    assert [r.tool_calls for r in build_rollup(lifecycle, events)] == [1, 1]


def test_windows_are_sorted_by_start_not_file_order():
    lifecycle = [start(60, 2), end(70, 2), start(0, 1), end(10, 1)]
    assert [w.index for w in milestone_windows(lifecycle)] == [1, 2]


def test_an_end_alone_yields_no_window():
    assert milestone_windows([end(10)]) == []


def test_the_late_end_of_an_interrupted_window_is_discarded():
    lifecycle = [start(0, 1), start(10, 2), end(20, 2, duration=10), end(30, 1, duration=30)]
    first, second = milestone_windows(lifecycle)
    assert (first.status, first.duration_s, first.end) == ("interrupted", None, second.start)
    assert (second.status, second.duration_s) == ("complete", 10.0)
    assert second.end == T0 + timedelta(seconds=20)


def test_an_end_for_another_index_closes_nothing():
    [window] = milestone_windows([start(0, 1), end(10, 2, duration=10)])
    assert (window.index, window.end, window.status, window.duration_s) == (1, None, "", None)


def test_unusable_start_records_give_no_window():
    bad_time = {**start(0), "timestamp": "not-a-time"}
    no_index = {"event_type": "MILESTONE_START", "timestamp": at(0)}
    no_time = {"event_type": "MILESTONE_START", "milestone_index": 1}
    assert milestone_windows([bad_time, no_index, no_time]) == []


def test_a_cli_record_with_an_unparseable_time_counts_in_no_row():
    lifecycle = [start(0, 1), end(10, 1), start(20, 2)]
    events = [{**use(5, "x"), "timestamp": "not-a-time"}]
    assert [r.tool_calls for r in build_rollup(lifecycle, events)] == [0, 0]


@pytest.mark.parametrize(
    "raw, expected",
    [("12.5", None), (True, None), (None, None), ([1], None), (7, 7.0), (10**400, None)],
)
def test_end_duration_values(raw, expected):
    [window] = milestone_windows([start(0), end(10, status="failed", duration=raw)])
    assert window.duration_s == expected
    assert type(window.duration_s) is type(expected)
    assert window.status == "failed"


@pytest.mark.parametrize("status", [None, 5, True, ["x"], "absent"])
def test_end_status_that_is_no_string(status):
    record = end(10, status=status)
    if status == "absent":
        del record["status"]
    [window] = milestone_windows([start(0), record])
    assert window.status == ""
    assert window.end is not None


def test_infinite_duration_is_kept(tmp_path):
    claude = tmp_path / ".claude"
    claude.mkdir()
    closing = json.dumps(end(10)).replace('"duration_seconds": null', '"duration_seconds": 1e400')
    (claude / "t.jsonl").write_text(json.dumps(start(0)) + "\n" + closing + "\n")
    [row] = load_rollup(tmp_path)
    assert row.duration_s == float("inf")


# -- foreman_session, edges and counts ----------------------------------------


def foreman_records():
    return [
        {**use(10, "c1"), "foreman_session": True},
        {**use(20, "c2"), "foreman_session": False},
        {**result(30, "c2", is_error=True), "foreman_session": False},
        {**prompt(40, session="x"), "foreman_session": False},
    ]


def test_another_sessions_records_are_not_counted():
    row = closed_row(foreman_records())
    assert (row.tool_calls, row.errors, row.phases, row.phase1_s) == (1, 0, 0, None)


def test_records_without_the_foreman_key_are_counted():
    events = foreman_records()
    for event in events:
        del event["foreman_session"]
    row = closed_row(events)
    assert (row.tool_calls, row.errors, row.phases, row.phase1_s) == (2, 2, 1, 0.0)


def test_only_the_json_false_filters():
    events = [
        {**use(n, f"c{n}"), "foreman_session": value}
        for n, value in enumerate((None, 0, "false"))
    ]
    assert closed_row(events).tool_calls == 3


EDGE_WINDOW = [
    {**start(0), "timestamp": "2026-01-01T10:00:00Z"},
    {**end(60), "timestamp": "2026-01-01T10:01:00Z"},
]


def edge_row(events):
    [row] = build_rollup(EDGE_WINDOW, events)
    return row


def stamped(stamp):
    return {"type": "tool_use", "timestamp": stamp}


def test_records_on_the_window_edges_count():
    assert edge_row([stamped("2026-01-01T10:00:00Z"), stamped("2026-01-01T10:01:00Z")]).tool_calls == 2


def test_prompt_stop_and_successful_result_are_no_calls_or_errors():
    row = edge_row([prompt(10), stop(20), result(30, "c", is_error=False)])
    assert (row.phases, row.tool_calls, row.errors) == (1, 0, 0)


def test_is_error_is_read_and_iserror_is_not():
    assert edge_row([result(30, "c", isError=True)]).errors == 0
    assert edge_row([result(30, "c", is_error=True)]).errors == 1


@pytest.mark.parametrize(
    "stamp, count",
    [
        ("2026-01-01T12:00:30+02:00", 1),
        ("2026-01-01T10:00:30+02:00", 0),
        ("2026-01-01T10:00:30", 1),
    ],
)
def test_offsets_and_naive_times(stamp, count):
    assert edge_row([stamped(stamp)]).tool_calls == count


def test_a_window_start_keeps_its_offset():
    [window] = milestone_windows(
        [{**start(0), "timestamp": "2026-01-01T12:00:00+02:00"}]
    )
    assert window.start == T0
    assert window.start.utcoffset() == timedelta(hours=2)


def test_only_a_string_call_id_can_go_unanswered():
    row = closed_row([use(10, 7), use(20, "c")])
    assert (row.tool_calls, row.errors) == (2, 0)


# -- phases -------------------------------------------------------------------


@pytest.mark.parametrize("number", [1, 2, 3, 12])
def test_prompt_phase_reads_the_number(number):
    assert prompt_phase(prompt(0, number)) == number


@pytest.mark.parametrize(
    "record",
    [
        {"prompt": "<task-notification> done"},
        {"prompt": "<task-notification> This invocation is Phase 2"},
        {"prompt": "please fix it"},
        {"prompt": "Phase 2 next"},
        {"prompt": None},
        {"prompt": 2},
        {},
    ],
)
def test_prompt_phase_is_none_for_other_records(record):
    assert prompt_phase(record) is None


def test_phases_counts_distinct_numbers():
    events = [
        prompt(0, 1, "a"),
        prompt(10, session="a", text="<task-notification> x"),
        prompt(20, 1, "b"),
        prompt(30, 2, "c"),
        rec("user_prompt_submit", 40, "d"),
    ]
    assert closed_row(events).phases == 2


def phase_time_records():
    return [
        prompt(10), stop(70),
        prompt(80, text="<task-notification> This invocation is Phase 2"), stop(90),
        prompt(120, session="b"), stop(150, "b"),
        prompt(180, 2, "c"), stop(225, "c"),
    ]


def test_phase_spans_with_a_notice_and_a_retry():
    row = closed_row(phase_time_records())
    assert (row.phase1_s, row.phase2_s) == (110.0, 45.0)


def test_phase_without_a_session_has_no_time():
    row = closed_row([e for e in phase_time_records() if e["session_id"] != "c"])
    assert row.phase2_s is None


def test_a_span_runs_to_the_latest_record_of_any_type():
    row = closed_row(phase_time_records() + [result(100, "z")])
    assert row.phase1_s == 120.0


def test_overlapping_sessions_count_their_union():
    events = [prompt(0), stop(50), prompt(30, session="b"), stop(80, "b")]
    assert closed_row(events).phase1_s == 80.0


def split_records():
    return [
        prompt(0),
        *call(10, 40, "t1", command=".venv/bin/pytest -q"),
        *call(20, 25, "r1"),
        *call(50, 60, "g1", command="git status"),
        *call(70, 80, "r2"),
        *call(75, 85, "r3"),
        stop(120),
        prompt(130, 2, "c"),
        *call(140, 170, "t2", "c", command="python -m pytest tests"),
        *call(172, 175, "r4", "c"),
        stop(180, "c"),
    ]


def assert_merged_split(row):
    assert (row.phase1_s, row.phase2_s) == (120.0, 50.0)
    assert splits(row) == (65.0, 30.0, 17.0, 30.0)
    assert row.other_s == 43.0
    assert sum(splits(row)) + row.other_s == row.duration_s == 185.0


def test_merged_split():
    assert_merged_split(closed_row(split_records(), 185))


def test_a_third_phase_has_no_time_of_its_own():
    row = closed_row(split_records() + [prompt(181, 3, "d"), stop(183, "d")], 185)
    assert row.phases == 3
    assert_merged_split(row)


def test_split_is_the_same_with_the_hook_log_reversed():
    assert_merged_split(closed_row(split_records()[::-1], 185))


def test_overlapping_test_runs_count_their_union():
    events = [
        prompt(0),
        *call(10, 30, "t1", command=".venv/bin/pytest -q"),
        *call(15, 20, "t2", command=".venv/bin/pytest -q"),
        stop(40),
    ]
    assert closed_row(events).p1_test_s == 20.0


def test_a_call_ends_at_its_first_result():
    events = [
        prompt(0),
        bash(10, ".venv/bin/pytest -q", "t"),
        result(20, "t"),
        result(40, "t"),
        stop(50),
    ]
    row = closed_row(events)
    assert (row.p1_test_s, row.p1_llm_s) == (10.0, 40.0)


def test_a_call_is_clipped_to_its_sessions_span():
    events = [prompt(0), bash(10, ".venv/bin/pytest -q", "t"), stop(20), result(45, "t", "b")]
    row = closed_row(events)
    assert (row.phase1_s, row.p1_test_s, row.p1_llm_s) == (20.0, 10.0, 10.0)


@pytest.mark.parametrize("extra", [{}, {"tool_use_id": 7}])
def test_a_call_without_a_string_id_loses_the_split(extra):
    events = [
        prompt(0),
        {**bash(10, "pytest", None), **extra},
        result(40, extra.get("tool_use_id")),
        stop(60),
    ]
    row = closed_row(events)
    assert row.phase1_s == 60.0
    assert (row.p1_llm_s, row.p1_test_s, row.other_s) == (None, None, None)


def test_only_the_phase_lacking_an_id_loses_its_split():
    events = [prompt(0), use(10), stop(20), prompt(30, 2, "b"), stop(40, "b")]
    row = closed_row(events, 50)
    assert splits(row) == (None, None, 10.0, 0.0)
    assert row.other_s is None


def test_an_unanswered_call_ends_at_the_next_record():
    events = [prompt(0), bash(30, "uv run pytest", "t"), *call(40, 45, "r")]
    row = closed_row(events)
    assert (row.phase1_s, row.p1_test_s, row.p1_llm_s, row.errors) == (45.0, 10.0, 30.0, 1)


def test_an_unanswered_call_with_no_later_record_is_no_error():
    events = [prompt(0), bash(30, "uv run pytest", "t"), prompt(35, 2, "b")]
    assert closed_row(events).errors == 0


@pytest.mark.parametrize("extra", [{}, {"session_id": None}])
def test_unanswered_calls_without_a_session_are_no_errors(extra):
    events = [{**use(10, "r1", None), **extra}, {**use(20, "r2", None), **extra}]
    row = closed_row(events)
    assert (row.tool_calls, row.errors) == (2, 0)


def test_a_record_at_the_same_time_is_not_later():
    events = [prompt(0), bash(10, "uv run pytest", "t"), stop(10)]
    assert closed_row(events).errors == 0


def test_an_unanswered_call_skips_records_at_its_own_time():
    events = [prompt(0), bash(10, "uv run pytest", "t"), *call(10, 12, "r"), stop(40)]
    row = closed_row(events)
    assert (row.p1_test_s, row.p1_llm_s, row.errors) == (2.0, 38.0, 1)


@pytest.mark.parametrize("command", [".venv/bin/pytest -q tests/test_data.py", "python -m pytest"])
def test_commands_that_are_test_runs(command):
    row = closed_row([prompt(0), *call(10, 20, "t", command=command), stop(30)])
    assert (row.p1_test_s, row.p1_llm_s) == (10.0, 20.0)


@pytest.mark.parametrize(
    "name, tool_input",
    [
        ("Bash", {"command": "ls .pytest_cache"}),
        ("Bash", {"command": "ls mypytest"}),
        ("Bash", {"command": "cat pytest.ini"}),
        ("Bash", {"command": "pip install pytest-timeout"}),
        ("Bash", {"command": "git diff"}),
        ("Read", {"command": "pytest"}),
        ("Bash", None),
        ("Bash", "ls"),
        ("Bash", {}),
    ],
)
def test_other_calls_are_not_test_runs(name, tool_input):
    events = [
        prompt(0),
        use(10, "t", name=name, tool_input=tool_input),
        result(20, "t"),
        stop(30),
    ]
    row = closed_row(events)
    assert (row.p1_test_s, row.p1_llm_s) == (0.0, 20.0)


def test_the_earliest_prompt_with_a_phase_names_the_session():
    events = [prompt(0, text="hello"), prompt(15), stop(70)]
    assert closed_row(events).phase1_s == 55.0


def test_a_later_phase_prompt_keeps_the_sessions_phase():
    row = closed_row([prompt(0), prompt(20, 2), stop(50)])
    assert (row.phase1_s, row.phase2_s) == (50.0, None)


def test_a_phase_prompt_without_a_session_opens_no_span():
    row = closed_row([prompt(0, session=None), stop(50)])
    assert (row.phases, row.phase1_s) == (1, None)


def test_overlapping_phases_give_a_negative_remainder():
    events = [prompt(0), stop(60), prompt(40, 2, "b"), stop(90, "b")]
    row = closed_row(events, 90)
    assert (row.phase1_s, row.phase2_s) == (60.0, 50.0)
    assert (row.p1_llm_s, row.p2_llm_s) == (60.0, 50.0)
    assert row.other_s == -20.0


# -- the open row on the clock ------------------------------------------------


def running_test():
    return [prompt(0), bash(30, "uv run pytest", "t")]


@pytest.mark.parametrize("now, test_s", [(50, 20.0), (60, 30.0)])
def test_the_running_call_grows(now, test_s):
    row = live_row(running_test(), now)
    assert (row.duration_s, row.p1_test_s, row.p1_llm_s, row.other_s) == (now, test_s, 30.0, 0.0)
    assert row.activity == "P1 Test"


def test_the_open_row_without_a_clock():
    row = clock_free_row(running_test())
    assert (row.phase1_s, row.p1_test_s, row.activity) == (30.0, 0.0, "")
    assert (row.duration_s, row.other_s) == (None, None)


def test_an_unanswered_call_with_a_later_record_stops_growing():
    row = live_row(running_test() + call(40, 45, "r"), 60)
    assert (row.p1_test_s, row.p1_llm_s, row.other_s) == (10.0, 45.0, 5.0)
    assert (row.activity, row.errors) == ("P1 LLM", 1)


def test_past_the_stale_cap_the_row_stops_growing():
    assert STALE_AFTER_S == 600.0
    expected = dataclasses.replace(clock_free_row(running_test()), activity="(stale)")
    assert live_row(running_test(), 631) == expected


@pytest.mark.parametrize("now", [629, 630])
def test_up_to_the_stale_cap_the_row_grows(now):
    assert live_row(running_test(), now).activity == "P1 Test"


@pytest.mark.parametrize("now, activity", [(601, "(stale)"), (600, "Other")])
def test_an_empty_window_is_measured_from_its_start(now, activity):
    assert live_row([], now).activity == activity


@pytest.mark.parametrize(
    "events, activity",
    [
        ([], "Other"),
        ([prompt(0)], "P1 LLM"),
        ([prompt(0), *call(10, 20, "r")], "P1 LLM"),
        (running_test(), "P1 Test"),
        ([prompt(0), use(10, "r")], "Other"),
        ([prompt(0), stop(10)], "Other"),
        ([prompt(0), stop(10), prompt(20, 2, "b")], "P2 LLM"),
        ([prompt(0, 2), bash(10, ".venv/bin/pytest -q", "t")], "P2 Test"),
        ([prompt(0, text="hello")], "Other"),
        ([prompt(0, 3)], "Other"),
    ],
)
def test_activity_names(events, activity):
    assert live_row(events, 40).activity == activity


@pytest.mark.parametrize(
    "tail, activity, p2_llm",
    [
        ([stop(30), prompt(30, 2, "b")], "P2 LLM", 10.0),
        ([prompt(30, 2, "b"), stop(30)], "Other", 0.0),
    ],
)
def test_equal_times_are_ordered_by_the_file(tail, activity, p2_llm):
    row = live_row([prompt(0), *tail], 40)
    assert (row.activity, row.p2_llm_s, row.p1_llm_s) == (activity, p2_llm, 30.0)


@pytest.mark.parametrize("now, other", [(30, 10.0), (45, 25.0)])
def test_time_after_a_stop_is_other_time(now, other):
    row = live_row([prompt(0), stop(20)], now)
    assert (row.other_s, row.p1_llm_s) == (other, 20.0)


def test_a_complete_window_is_not_on_the_clock():
    lifecycle = [start(0, 1), end(10, 1, duration=10), start(20, 2)]
    events = [prompt(0), stop(5)]
    without = build_rollup(lifecycle, events)
    with_now = build_rollup(lifecycle, events, T0 + timedelta(seconds=30))
    assert with_now[0] == without[0]
    assert with_now[1].duration_s == 10.0


@pytest.mark.parametrize("call_at", [34.234786, 34.234788])
def test_parts_are_summed_once(call_at):
    row = live_row([prompt(0), bash(call_at, "uv run pytest", "t")], 50.061567)
    assert row.other_s == 0.0
    assert min(row.p1_llm_s, row.p1_test_s, row.other_s) >= 0


def test_now_is_no_earlier_than_the_latest_record():
    row = live_row(running_test(), 25)
    assert (row.duration_s, row.p1_llm_s, row.p1_test_s, row.other_s) == (30.0, 30.0, 0.0, 0.0)


def test_now_is_no_earlier_than_the_start():
    row = live_row([], -5)
    assert (row.duration_s, row.other_s, row.activity) == (0.0, 0.0, "Other")


# -- the fixture and load_rollup ----------------------------------------------


def test_fixture_rollup_values():
    rows = load_rollup(SAMPLE_RUN)
    assert [dataclasses.astuple(row) for row in rows] == [
        (1, "complete", 42.5, 2, 2, 1, 0.0, None, 0.0, 0.0, None, None, 42.5, "", "3"),
        (2, "complete", 63.0, 1, 1, 1, 0.0, None, 0.0, 0.0, None, None, 63.0, "", "0"),
        (3, "", None, 1, 0, 0, None, None, None, None, None, None, None, "", "-"),
    ]


def test_load_rollup_signature():
    hints = typing.get_type_hints(load_rollup)
    assert hints == {
        "project_dir": Path,
        "thread": str | None,
        "now": datetime | None,
        "return": list[MilestoneRollup],
    }
    assert load_rollup.__defaults__ == (None, None)
    field_types = typing.get_type_hints(MilestoneRollup)
    for name in ("index", "tool_calls", "errors"):
        assert field_types[name] is int
    for name in ("status", "activity"):
        assert field_types[name] is str
    for name in ("duration_s", "other_s", *SPLITS):
        assert field_types[name] == float | None


def test_load_rollup_puts_the_open_row_on_the_clock():
    now = datetime(2026, 8, 29, 10, 3, 30, tzinfo=timezone.utc)
    rows = load_rollup(SAMPLE_RUN, now=now)
    assert rows[2].duration_s == 30.0
    assert rows[:2] == load_rollup(SAMPLE_RUN)[:2]


def test_load_rollup_errors(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_rollup(tmp_path)
    (tmp_path / ".claude" / "dir.jsonl").mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        load_rollup(tmp_path, thread="missing")
    with pytest.raises(IsADirectoryError):
        load_rollup(tmp_path)


# -- sources ------------------------------------------------------------------


def set_mtime(path, seconds):
    os.utime(path, (seconds, seconds))


@pytest.mark.parametrize("newest, other", [("a-run", "z-run"), ("z-run", "a-run")])
def test_the_newest_lifecycle_stream_is_picked(tmp_path, newest, other):
    claude = tmp_path / ".claude"
    set_mtime(write_lines(claude / f"{newest}.jsonl", []), 2000)
    set_mtime(write_lines(claude / f"{other}.jsonl", []), 1000)
    set_mtime(write_lines(claude / "claude_code_events.jsonl", []), 3000)
    hook_log = claude / "claude_code_events.jsonl"
    assert resolve_event_sources(tmp_path) == (claude / f"{newest}.jsonl", hook_log)
    assert resolve_event_sources(tmp_path, other) == (claude / f"{other}.jsonl", hook_log)


def test_a_directory_is_a_lifecycle_candidate(tmp_path):
    claude = tmp_path / ".claude"
    set_mtime(write_lines(claude / "file.jsonl", []), 1000)
    (claude / "dir.jsonl").mkdir()
    set_mtime(claude / "dir.jsonl", 2000)
    assert resolve_event_sources(tmp_path)[0] == claude / "dir.jsonl"


@pytest.mark.parametrize("thread", [None, "t"])
@pytest.mark.parametrize("as_file", [False, True])
def test_missing_claude_directory_message(tmp_path, thread, as_file):
    if as_file:
        (tmp_path / ".claude").write_text("x")
    with pytest.raises(FileNotFoundError) as caught:
        resolve_event_sources(tmp_path, thread)
    assert str(caught.value) == f".claude directory not found: {tmp_path / '.claude'}"


def test_missing_stream_messages(tmp_path):
    claude = tmp_path / ".claude"
    write_lines(claude / "claude_code_events.jsonl", [])
    with pytest.raises(FileNotFoundError) as caught:
        resolve_event_sources(tmp_path, "t")
    assert str(caught.value) == f"Lifecycle file not found: {claude / 't.jsonl'}"
    with pytest.raises(FileNotFoundError) as caught:
        resolve_event_sources(tmp_path)
    assert str(caught.value) == f"No lifecycle candidate found in {claude}"


def test_read_jsonl_missing_path_and_directory(tmp_path):
    assert read_jsonl(tmp_path / "none.jsonl") == []
    with pytest.raises(OSError):
        read_jsonl(tmp_path)


def test_read_jsonl_skips_what_is_not_an_object(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_bytes(
        b'{"n": 1}\n\xff\xfe junk\n"text"\n7\n[1, 2]\n{broken\n{"s": "x\xffy"}\n'
    )
    assert read_jsonl(path) == [{"n": 1}, {"s": "x\ufffdy"}]


def test_read_jsonl_skips_deep_nesting(tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text('{"n": 1}\n' + "[" * 200_000 + '\n{"n": 2}\n')
    assert read_jsonl(path) == [{"n": 1}, {"n": 2}]


# -- declarations -------------------------------------------------------------


ITEM = "-   **What I did:** something\n"
SECTION = "### Assumptions & Spec Gaps"

RETROSPECTIVE = "".join(
    [
        "# Log\n\n",
        f"## Milestone 12 - Twelve\n{SECTION}\n{ITEM * 3}",
        f"## Milestone 5 - Five\n{SECTION} (REQUIRED)\n{ITEM}",
        "- **What I did:** one space\n  - **What I did:** indented\n",
        f"### Future Improvements\n{ITEM}",
        f"## Milestone 4 - Four\n{SECTION}\nNone declared.\n",
        "## Milestone 3 - Three\n### Summary\nText.\n",
        f"## Milestone 3 - Three, older\n{SECTION}\n{ITEM}",
        f"## Milestone 2 - Two\n{SECTION}\n{ITEM}",
        f"## Notes\n{SECTION}\n{ITEM}",
        "## Milestone 1 - One\n### Summary\nText.\n",
        f"## Appendix\n{SECTION}\n{ITEM}",
    ]
)


def write_retrospective(project, data):
    (project / ".ai").mkdir()
    (project / ".ai" / "RETROSPECTIVE.md").write_bytes(data)


@pytest.mark.parametrize("prefix", [b"", b"\xff\n"])
def test_read_declarations_counts(tmp_path, prefix):
    write_retrospective(tmp_path, prefix + RETROSPECTIVE.encode())
    assert read_declarations(tmp_path) == {
        12: "3", 5: "2", 4: "0", 3: "?", 2: "1", 1: "?",
    }


@pytest.mark.parametrize("as_directory", [False, True])
def test_no_readable_retrospective(tmp_path, as_directory):
    shutil.copytree(SAMPLE_RUN / ".claude", tmp_path / ".claude")
    if as_directory:
        (tmp_path / ".ai" / "RETROSPECTIVE.md").mkdir(parents=True)
    assert read_declarations(tmp_path) == {}
    assert [row.declarations for row in load_rollup(tmp_path)] == ["-", "-", "-"]


@pytest.mark.parametrize("now", [None, 85, 5000])
def test_a_count_goes_to_the_last_ended_window_of_its_index(now):
    lifecycle = [
        start(0, 1), start(10, 1), end(20, 1),
        start(30, 2), end(40, 2),
        start(50, 4), end(60, 4, status="failed"),
        start(70, 3),
    ]
    clock = None if now is None else T0 + timedelta(seconds=now)
    counted = build_rollup(lifecycle, [], clock, {1: "2", 2: "0", 3: "1"})
    assert [row.declarations for row in counted] == ["-", "2", "0", "-", "-"]
    assert [row.declarations for row in build_rollup(lifecycle, [], clock)] == ["-"] * 5


# -- project discovery ---------------------------------------------------------

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


def copy_sample_root(tmp_path):
    return Path(shutil.copytree(SAMPLE_ROOT, tmp_path / "root"))


def make_stream(root, name, records=None, filename="thread.jsonl"):
    records = [start(0)] if records is None else records
    return write_lines(root / name / ".claude" / filename, records)


def date_streams(project, mtime):
    for path in (project / ".claude").glob("*.jsonl"):
        os.utime(path, (mtime, mtime))


def summaries(projects):
    return {p.name: (p.milestones, p.latest_status) for p in projects}


def tree_state(root):
    return {
        path: (path.read_bytes() if path.is_file() else None, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
    }


def test_list_projects_reads_the_sample_root():
    before = tree_state(SAMPLE_ROOT)
    projects = list_projects(SAMPLE_ROOT)
    assert len(projects) == 2
    assert summaries(projects) == {"alpha": (2, "complete"), "beta": (1, "")}
    assert {p.path for p in projects} == {SAMPLE_ROOT / "alpha", SAMPLE_ROOT / "beta"}
    assert tree_state(SAMPLE_ROOT) == before


def test_list_projects_skips_what_is_no_project(tmp_path):
    root = copy_sample_root(tmp_path)
    (root / "plain.txt").write_text("x", encoding="utf-8")
    (root / "odd").mkdir()
    (root / "odd" / ".claude").write_text("x", encoding="utf-8")
    assert sorted(p.name for p in list_projects(root)) == ["alpha", "beta"]
    assert [f.name for f in dataclasses.fields(ProjectInfo)] == [
        "name", "path", "milestones", "latest_status", "modified",
    ]


@pytest.mark.parametrize("newer", ["alpha", "beta"])
def test_list_projects_puts_the_newest_first(tmp_path, newer):
    root = copy_sample_root(tmp_path)
    older = "beta" if newer == "alpha" else "alpha"
    date_streams(root / newer, 2_000_000)
    date_streams(root / older, 1_000_000)
    assert [p.name for p in list_projects(root)] == [newer, older]


def test_list_projects_skips_a_directory_it_cannot_stat_into(tmp_path):
    root = copy_sample_root(tmp_path)
    make_stream(root, "locked")
    (root / "locked").chmod(0)
    try:
        names = sorted(p.name for p in list_projects(root))
    finally:
        (root / "locked").chmod(0o755)
    assert names == ["alpha", "beta"]


def test_list_projects_breaks_ties_by_name(tmp_path):
    for name in ("zeta", "beta", "alpha", "gamma"):
        make_stream(tmp_path, name)
        date_streams(tmp_path / name, 1_000_000)
    assert [p.name for p in list_projects(tmp_path)] == [
        "alpha", "beta", "gamma", "zeta",
    ]


@pytest.mark.parametrize(
    "newest", ["one.jsonl", "two.jsonl", "claude_code_events.jsonl"]
)
def test_modified_is_the_newest_stream(tmp_path, newest):
    for filename in ("one.jsonl", "two.jsonl", "claude_code_events.jsonl"):
        path = make_stream(tmp_path, "p", filename=filename)
        os.utime(path, (1_000_000, 1_000_000))
    os.utime(tmp_path / "p" / ".claude" / newest, (2_000_000, 2_000_000))
    settings = tmp_path / "p" / ".claude" / "settings.json"
    settings.write_text("{}", encoding="utf-8")
    os.utime(settings, (3_000_000, 3_000_000))
    [info] = list_projects(tmp_path)
    assert info.modified == 2_000_000


def test_a_project_without_a_stream_sorts_last(tmp_path):
    (tmp_path / "aaa" / ".claude").mkdir(parents=True)
    make_stream(tmp_path, "zzz")
    first, last = list_projects(tmp_path)
    assert first.name == "zzz"
    assert (last.name, last.modified, last.milestones, last.latest_status) == (
        "aaa", 0.0, 0, "",
    )


def test_an_unreadable_lifecycle_stream_degrades_one_project(tmp_path):
    root = copy_sample_root(tmp_path)
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    projects = list_projects(root)
    assert summaries(projects) == {
        "alpha": (2, "complete"), "beta": (1, ""), "gamma": (0, ""),
    }


def test_a_failing_stat_degrades_one_project(tmp_path):
    root = copy_sample_root(tmp_path)
    make_stream(root, "gamma")
    (root / "gamma" / ".claude" / "gone.jsonl").symlink_to(tmp_path / "nowhere")
    assert summaries(list_projects(root)) == {
        "alpha": (2, "complete"), "beta": (1, ""), "gamma": (0, ""),
    }


def test_latest_status_is_the_last_windows(tmp_path):
    stream = make_stream(tmp_path, "p", [start(0, 1), start(10, 2)])
    assert summaries(list_projects(tmp_path)) == {"p": (2, "")}
    write_lines(stream, [start(0, 1), start(10, 2), end(20, 2)])
    assert summaries(list_projects(tmp_path)) == {"p": (2, "complete")}


def test_an_infinite_duration_still_lists(tmp_path):
    stream = make_stream(tmp_path, "p", [start(0)])
    line = json.dumps(end(10, duration="D")).replace('"D"', "1e400")
    stream.write_text(json.dumps(start(0)) + "\n" + line + "\n", encoding="utf-8")
    assert summaries(list_projects(tmp_path)) == {"p": (1, "complete")}


def test_package_exports_project_discovery():
    assert {"ProjectInfo", "list_projects"} <= set(delta_tui.__all__)
    assert delta_tui.ProjectInfo is ProjectInfo
    assert delta_tui.list_projects is list_projects
    assert not {"SelectionScreen", "RollupScreen", "FeedScreen"} & set(delta_tui.__all__)


def test_list_projects_signature(tmp_path):
    assert typing.get_type_hints(list_projects) == {
        "root": Path, "return": list[ProjectInfo],
    }
    with pytest.raises(TypeError):
        list_projects()
    hints = typing.get_type_hints(ProjectInfo)
    assert (hints["name"], hints["milestones"], hints["latest_status"]) == (str, int, str)
    plain = tmp_path / "plain"
    plain.write_text("x", encoding="utf-8")
    for root in (tmp_path / "missing", plain):
        with pytest.raises(OSError):
            list_projects(root)


# -- the event feed -----------------------------------------------------------


def one_window(events):
    """The feed of one closed window, without its two milestone events."""
    feed = build_feed([start(0), end(100)], events)
    return [e for e in feed if e.kind not in ("milestone_start", "milestone_end")]


def kinds(feed):
    return [event.kind for event in feed]


def notice(seconds, session="a"):
    text = "<task-notification> This invocation is Phase 1"
    return prompt(seconds, session=session, text=text)


def writing_call(writes, *results):
    record = use(10, "w1", name="Bash")
    record["writes"] = writes
    return [record, *results]


def write_labels(writes):
    feed = one_window(writing_call(writes, result(11, "w1")))
    return [e.label for e in feed if e.kind == "write"]


def test_follow_event_is_a_plain_dataclass_with_these_fields():
    names = [f.name for f in dataclasses.fields(FollowEvent)]
    assert names == ["kind", "ts", "milestone", "label", "phase", "is_error"]
    event = FollowEvent("stop", T0, None)
    assert (event.label, event.phase, event.is_error) == ("", None, False)
    event.label = "changed"
    assert event.label == "changed"


def test_fixture_feed_is_in_time_order_with_one_error():
    lifecycle, events = resolve_event_sources(SAMPLE_RUN)

    def snapshot():
        return {
            path: (path.read_bytes(), path.stat().st_mtime_ns)
            for path in SAMPLE_RUN.rglob("*")
            if path.is_file()
        }

    before = snapshot()
    feed = load_feed(SAMPLE_RUN)
    assert snapshot() == before
    assert feed == build_feed(read_jsonl(lifecycle), read_jsonl(events))
    assert [e.ts for e in feed] == sorted(e.ts for e in feed)
    [error] = [e for e in feed if e.is_error]
    assert (error.kind, error.label) == ("tool", "Edit")
    # The errored result gives one tool event at its own instant.
    assert [e for e in feed if e.ts == error.ts] == [error]


@pytest.mark.parametrize("newest", ["t1", "t2"])
def test_load_feed_reads_the_named_thread_only(tmp_path, newest):
    claude = tmp_path / ".claude"
    write_lines(claude / "t1.jsonl", [start(0, 1)])
    write_lines(claude / "t2.jsonl", [start(0, 2), end(10, 2)])
    for name in ("t1", "t2"):
        stamp = 2_000_000 if name == newest else 1_000_000
        os.utime(claude / f"{name}.jsonl", (stamp, stamp))
    assert [e.milestone for e in load_feed(tmp_path, "t1")] == [1]
    assert [e.milestone for e in load_feed(tmp_path, "t2")] == [2, 2]


@pytest.mark.parametrize("extra", [{}, {"is_error": False}])
def test_a_successful_result_gives_the_write_and_no_tool(extra):
    writes = ["/b/tests/test_x.py", "/b/conftest.py"]
    feed = one_window(writing_call(writes, result(11, "w1", tool_name="Bash", **extra)))
    assert kinds(feed) == ["tool", "write"]
    assert feed[0].label == "Bash"
    assert (feed[1].ts, feed[1].milestone) == (T0 + timedelta(seconds=11), 1)
    assert feed[1].label == "test_x.py, conftest.py"


def test_an_error_result_gives_its_tool_then_the_write():
    feed = one_window(writing_call(["/b/x.py"], result(11, "w1", is_error=True)))
    assert kinds(feed) == ["tool", "tool", "write"]
    assert [e.is_error for e in feed] == [False, True, False]


def test_an_unanswered_call_writes_nothing():
    assert kinds(one_window(writing_call(["/b/x.py"]))) == ["tool"]
    other = result(11, "another")
    assert kinds(one_window(writing_call(["/b/x.py"], other))) == ["tool"]


def test_only_the_first_answer_writes():
    answers = (result(12, "w1"), result(11, "w1"))
    [written] = [
        e for e in one_window(writing_call(["/b/x.py"], *answers)) if e.kind == "write"
    ]
    assert written.ts == T0 + timedelta(seconds=11)


@pytest.mark.parametrize(
    ("writes", "labels"),
    [
        ([], []),
        (None, []),
        ("/b/x.py", []),
        ({"/b/x.py": 1}, []),
        ([7, "/b/x.py"], ["x.py"]),
        ([7], []),
        ([""], []),
        (["/"], []),
        (["", "/"], []),
        (["", "/b/x.py"], ["x.py"]),
    ],
)
def test_what_a_write_names(writes, labels):
    assert write_labels(writes) == labels


def test_a_call_without_writes_gives_no_write():
    events = [use(10, "w1"), result(11, "w1")]
    assert kinds(one_window(events)) == ["tool"]


def test_prompts_tools_and_stops_interleave():
    events = [
        prompt(1, 1, "a"),
        use(2, session="a"),
        stop(3, "a"),
        notice(4, "a"),
        use(5, session="a"),
        stop(6, "a"),
        prompt(7, 2, "b"),
        stop(8, "b"),
    ]
    feed = one_window(events)
    assert kinds(feed) == ["prompt", "tool", "stop", "tool", "prompt", "stop"]
    assert [e.phase for e in feed if e.kind == "prompt"] == [1, 2]
    assert {e.label for e in feed if e.kind == "prompt"} == {""}


def test_other_prompts_emit_nothing_and_a_sessionless_stop_emits():
    events = [
        rec("user_prompt_submit", 1),
        prompt(2, text="please fix it"),
        stop(3, None),
    ]
    assert kinds(one_window(events)) == ["stop"]
    explicit = {**stop(3, None), "session_id": None}
    assert kinds(one_window([explicit])) == ["stop"]


def test_a_phase_prompt_gets_the_first_stop_of_its_session():
    events = [prompt(1), notice(2), stop(3)]
    assert kinds(one_window(events)) == ["prompt", "stop"]
    others = [stop(4, "x"), prompt(5, session="x", text="hello"), stop(6, "x")]
    assert kinds(one_window(events + others)) == ["prompt", "stop"]
    assert kinds(one_window(events + [stop(7)])) == ["prompt", "stop"]


def test_a_stop_before_its_phase_prompt_emits_nothing():
    feed = one_window([stop(1), prompt(2), stop(3)])
    assert [(e.kind, e.ts) for e in feed] == [
        ("prompt", T0 + timedelta(seconds=2)),
        ("stop", T0 + timedelta(seconds=3)),
    ]


def test_each_phase_prompt_gets_its_own_stop():
    events = [prompt(1, 1), stop(2), prompt(3, 2), stop(4)]
    assert kinds(one_window(events)) == ["prompt", "stop", "prompt", "stop"]


def test_stops_pair_in_time_order_and_file_order_among_ties():
    assert kinds(one_window([stop(2), prompt(1)])) == ["prompt", "stop"]
    assert kinds(one_window([prompt(1), stop(1)])) == ["prompt", "stop"]
    assert kinds(one_window([stop(1), prompt(1)])) == ["prompt"]


def test_tools_are_in_time_order_and_file_order_among_ties():
    events = [
        use(5, "b", name="Second"),
        use(5, "a", name="First"),
        use(1, "c", name="Early"),
    ]
    assert [e.label for e in one_window(events)] == ["Early", "Second", "First"]


def test_the_feed_shows_a_retried_phase_twice():
    events = [
        prompt(1, 1, "a"),
        notice(2, "a"),
        prompt(3, 1, "b"),
        prompt(4, 2, "c"),
        rec("user_prompt_submit", 5, "d"),
    ]
    assert [e.phase for e in one_window(events)] == [1, 1, 2]


def test_events_are_attributed_to_the_first_window_holding_them():
    lifecycle = [start(0, 1), start(20, 2), end(40, 2)]
    events = [use(10), use(30), use(20, name="Edge"), use(0, name="Opening")]
    feed = build_feed(lifecycle, events)
    tools = {e.ts: e.milestone for e in feed if e.kind == "tool"}
    moment = lambda seconds: T0 + timedelta(seconds=seconds)
    assert tools == {moment(0): 1, moment(10): 1, moment(20): 1, moment(30): 2}
    [second_start] = [
        e for e in feed if e.kind == "milestone_start" and e.ts == moment(20)
    ]
    assert second_start.milestone == 2
    windows = milestone_windows(lifecycle)
    assert attribute_milestone(moment(20), windows[::-1]) == 1
    assert attribute_milestone(moment(40), windows) == 2
    assert attribute_milestone(moment(41), windows) is None
    assert attribute_milestone(moment(-1), windows) is None


def test_an_open_window_holds_everything_after_its_start():
    windows = milestone_windows([start(0, 3)])
    assert attribute_milestone(T0 + timedelta(days=9), windows) == 3


def test_milestone_events_keep_their_own_index_and_status():
    lifecycle = [
        start(0, 1),
        start(0, 2),
        end(5, 2, status="failed"),
        end(6, 1, status="late"),
    ]
    assert [(e.kind, e.milestone, e.label) for e in build_feed(lifecycle, [])] == [
        ("milestone_start", 1, ""),
        ("milestone_start", 2, ""),
        ("milestone_end", 2, "failed"),
        ("milestone_end", 1, "late"),
    ]


@pytest.mark.parametrize("status", [5, None, True, ["complete"]])
def test_a_feed_end_status_that_is_no_string(status):
    feed = build_feed([start(0), end(5, status=status)], [])
    assert feed[-1].label == ""


def marked_records():
    records = [
        use(1, "t1", name="Kept"),
        use(2, "t2", name="Gone"),
        result(3, "t2", is_error=True, tool_name="Gone"),
        prompt(4, 1, "x"),
        stop(5, None),
    ]
    for position, record in enumerate(records):
        record["foreman_session"] = position == 0
    return records


def test_another_sessions_records_give_no_feed_event():
    records = marked_records()
    [only] = one_window(records)
    assert (only.kind, only.label) == ("tool", "Kept")
    for record in records:
        del record["foreman_session"]
    feed = one_window(records)
    assert kinds(feed) == ["tool", "tool", "tool", "prompt", "stop"]
    assert [e.is_error for e in feed] == [False, False, True, False, False]


@pytest.mark.parametrize("mark", [None, 0, "false"])
def test_only_the_json_false_leaves_the_feed(mark):
    assert kinds(one_window([use(1, foreman_session=mark)])) == ["tool"]


def test_unusable_records_give_no_feed_event():
    assert one_window([{**use(1), "timestamp": "not-a-time"}]) == []
    lifecycle = [start(0), start(1), start(2), end(3)]
    del lifecycle[0]["milestone_index"]
    del lifecycle[1]["timestamp"]
    lifecycle[2]["timestamp"] = "not-a-time"
    del lifecycle[3]["milestone_index"]
    assert build_feed(lifecycle, []) == []


@pytest.mark.parametrize("name", [None, 7])
def test_a_tool_name_that_is_no_string_labels_nothing(name):
    events = [use(1, "t1", name=name), result(2, "t1", is_error=True, tool_name=name)]
    assert [e.label for e in one_window(events)] == ["", ""]


def test_only_tool_name_labels_a_tool():
    camel_use = rec("tool_use", 1, toolName="Read")
    camel_error = rec("tool_result", 2, toolName="Read", is_error=True)
    feed = one_window([camel_use, camel_error, use(3, name="Grep")])
    assert [e.label for e in feed] == ["", "", "Grep"]
    named = rec("tool_result", 4, tool_name="Edit", is_error=True)
    [error] = one_window([named])
    assert (error.label, error.is_error) == ("Edit", True)
    assert one_window([rec("tool_result", 5, tool_name="Edit", isError=True)]) == []


def test_package_exports_the_feed():
    for name in ("FollowEvent", "attribute_milestone", "build_feed", "load_feed"):
        assert name in delta_tui.__all__
        assert hasattr(delta_tui, name)


def test_load_feed_and_follow_event_signatures():
    hints = typing.get_type_hints(load_feed)
    assert hints == {
        "project_dir": Path,
        "thread": str | None,
        "return": list[FollowEvent],
    }
    parameters = inspect.signature(load_feed).parameters
    assert list(parameters) == ["project_dir", "thread"]
    assert parameters["project_dir"].default is inspect.Parameter.empty
    assert parameters["thread"].default is None
    with pytest.raises(TypeError):
        load_feed()
    assert typing.get_type_hints(FollowEvent) == {
        "kind": str,
        "ts": datetime,
        "milestone": int | None,
        "label": str,
        "phase": int | None,
        "is_error": bool,
    }


def test_load_feed_over_a_project(tmp_path):
    claude = tmp_path / ".claude"
    write_lines(claude / "thread.jsonl", [start(0), end(10)])
    naive_stop = {**stop(6), "timestamp": "2026-01-01T10:00:06"}
    write_lines(
        claude / "claude_code_events.jsonl",
        [
            prompt(1),
            use(2, "w1", name="Bash", writes=["/b/x.py"]),
            use(3, "m1", name="Marked", foreman_session=False),
            result(4, "w1"),
            naive_stop,
        ],
    )
    feed = load_feed(tmp_path)
    assert kinds(feed) == [
        "milestone_start", "prompt", "tool", "write", "stop", "milestone_end",
    ]
    assert all(e.ts.utcoffset() is not None for e in feed)
    assert "Marked" not in [e.label for e in feed]


def test_load_feed_errors(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path)
    write_lines(tmp_path / ".claude" / "thread.jsonl", [start(0)])
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path, "absent")
    (tmp_path / ".claude" / "folder.jsonl").mkdir()
    with pytest.raises(OSError):
        load_feed(tmp_path, "folder")
