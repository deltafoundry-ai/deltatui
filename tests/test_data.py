import json
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import delta_tui
from delta_tui.data import (
    MilestoneRollup,
    MilestoneWindow,
    ProjectInfo,
    build_rollup,
    list_projects,
    load_rollup,
    milestone_windows,
    read_jsonl,
    resolve_event_sources,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def ts(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def start(index, s):
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": ts(s)}


def end(index, s, status="complete", dur=1.5):
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "status": status,
        "duration_seconds": dur,
        "timestamp": ts(s),
    }


def cli(kind, s, **extra):
    return {"type": kind, "timestamp": ts(s), **extra}


def snapshot(root: Path):
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


# ---- exports ----------------------------------------------------------


def test_package_exports():
    assert delta_tui.MilestoneWindow is MilestoneWindow
    assert delta_tui.MilestoneRollup is MilestoneRollup
    assert delta_tui.load_rollup is load_rollup
    assert delta_tui.read_jsonl is read_jsonl


def test_rollup_field_order():
    assert list(MilestoneRollup.__dataclass_fields__) == [
        "index", "status", "duration_s", "tool_calls", "errors", "phases",
    ]


# ---- fixture ----------------------------------------------------------


def test_sample_run_rollup_values():
    rows = load_rollup(FIXTURE)
    assert [
        (r.index, r.status, r.duration_s, r.tool_calls, r.errors, r.phases)
        for r in rows
    ] == [
        (1, "complete", 42.5, 2, 1, 1),
        (2, "complete", 63.0, 1, 0, 1),
        (3, "", None, 1, 0, 0),
    ]


def test_sample_run_with_thread():
    assert load_rollup(FIXTURE, "sample-thread") == load_rollup(FIXTURE)


def test_load_rollup_is_read_only():
    before = snapshot(FIXTURE)
    load_rollup(FIXTURE)
    load_rollup(FIXTURE, "sample-thread")
    assert snapshot(FIXTURE) == before


# ---- milestone_windows / build_rollup ---------------------------------


def test_interrupted_window():
    lifecycle = [start(1, 0), start(2, 10), end(2, 20)]
    events = [cli("tool_use", 5), cli("tool_use", 15)]
    windows = milestone_windows(lifecycle)
    assert len(windows) == 2
    assert windows[0].status == "interrupted"
    assert windows[0].duration_s is None
    assert windows[0].end == windows[1].start
    assert windows[1].status == "complete"
    assert [r.tool_calls for r in build_rollup(lifecycle, events)] == [1, 1]


def test_resumed_milestone():
    lifecycle = [start(1, 0), start(1, 10), end(1, 20)]
    events = [cli("tool_use", 5), cli("tool_use", 15)]
    windows = milestone_windows(lifecycle)
    assert len(windows) == 2
    assert windows[0].status == "interrupted"
    assert windows[0].duration_s is None
    assert windows[0].end == windows[1].start
    assert windows[1].status == "complete"
    rows = build_rollup(lifecycle, events)
    assert [r.tool_calls for r in rows] == [1, 1]
    assert [r.index for r in rows] == [1, 1]


def test_open_window_remains_open():
    (w,) = milestone_windows([start(1, 0)])
    assert (w.end, w.status, w.duration_s) == (None, "", None)


def test_foreign_session_filtering():
    lifecycle = [start(1, 0), end(1, 100)]
    events = [
        cli("tool_use", 10, foreman_session=True),
        cli("tool_use", 20, foreman_session=False),
        cli("tool_result", 30, is_error=True, foreman_session=False),
        cli("user_prompt_submit", 40, foreman_session=False),
    ]
    (row,) = build_rollup(lifecycle, events)
    assert (row.tool_calls, row.errors, row.phases) == (1, 0, 0)

    for e in events:
        e.pop("foreman_session")
    (row,) = build_rollup(lifecycle, events)
    assert (row.tool_calls, row.errors, row.phases) == (2, 1, 1)


def test_foreman_session_non_bool_counts():
    lifecycle = [start(1, 0), end(1, 100)]
    events = [cli("tool_use", 10, foreman_session=0), cli("tool_use", 11, foreman_session=None)]
    (row,) = build_rollup(lifecycle, events)
    assert row.tool_calls == 2


def test_orphan_end_alone_yields_no_window():
    assert milestone_windows([end(1, 5)]) == []


def test_late_end_for_interrupted_window_discarded():
    windows = milestone_windows([start(1, 0), start(2, 10), end(2, 20), end(1, 30)])
    assert len(windows) == 2
    assert windows[0].index == 1
    assert windows[0].status == "interrupted"
    assert windows[0].end == T0 + timedelta(seconds=10)
    assert windows[0].duration_s is None
    assert windows[1].index == 2
    assert windows[1].status == "complete"


def test_windows_sorted_by_start_not_file_order():
    windows = milestone_windows([start(2, 50), start(1, 10)])
    # file order is authoritative for pairing; output is sorted by start
    assert [w.index for w in windows] == [1, 2]
    assert windows[0].status == ""  # START 1 came last in file: still open
    assert windows[1].status == "interrupted"


def test_records_missing_fields_skipped():
    lifecycle = [
        {"event_type": "MILESTONE_START", "milestone_index": 1},
        {"event_type": "MILESTONE_START", "timestamp": ts(0)},
        start(2, 5),
    ]
    assert [w.index for w in milestone_windows(lifecycle)] == [2]


def test_invalid_timestamps():
    bad_start = {"event_type": "MILESTONE_START", "milestone_index": 1, "timestamp": "not-a-time"}
    assert milestone_windows([bad_start]) == []

    lifecycle = [start(1, 0), end(1, 100)]
    events = [cli("tool_use", 10)]
    events.append({"type": "tool_use", "timestamp": "not-a-time"})
    (row,) = build_rollup(lifecycle, events)
    assert row.tool_calls == 1


def test_naive_and_z_timestamps():
    lifecycle = [
        {"event_type": "MILESTONE_START", "milestone_index": 1, "timestamp": "2026-01-01T12:00:00"},
        {"event_type": "MILESTONE_END", "milestone_index": 1, "status": "complete",
         "duration_seconds": 3, "timestamp": "2026-01-01T12:01:00Z"},
    ]
    events = [{"type": "tool_use", "timestamp": "2026-01-01T12:00:30Z"}]
    (row,) = build_rollup(lifecycle, events)
    assert row.tool_calls == 1


def test_events_outside_window_not_counted():
    lifecycle = [start(1, 10), end(1, 20)]
    events = [cli("tool_use", 5), cli("tool_use", 25), cli("tool_use", 15)]
    (row,) = build_rollup(lifecycle, events)
    assert row.tool_calls == 1


def test_camelcase_fields_not_read():
    lifecycle = [start(1, 0), end(1, 100)]
    events = [
        {"type": "tool_result", "isError": True, "timestamp": ts(10)},
        {"type": "tool_use", "toolName": "Read", "timestamp": ts(11)},
        cli("tool_result", 12, is_error=True),
    ]
    (row,) = build_rollup(lifecycle, events)
    assert row.errors == 1
    assert row.tool_calls == 1

    events = [{"type": "tool_result", "isError": True, "timestamp": ts(10)}]
    (row,) = build_rollup(lifecycle, events)
    assert row.errors == 0


# ---- read_jsonl -------------------------------------------------------


def test_read_jsonl_missing_file(tmp_path):
    assert read_jsonl(tmp_path / "nope.jsonl") == []


def test_read_jsonl_directory_raises(tmp_path):
    with pytest.raises(OSError):
        read_jsonl(tmp_path)


def test_read_jsonl_non_utf8_replaced(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_bytes(b'{"a": "bad\xff\xfebytes"}\n')
    (rec,) = read_jsonl(p)
    assert "�" in rec["a"]


def test_read_jsonl_skips_bad_lines(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_text('{"a": 1}\nnot json\n[1, 2]\n"str"\n42\nnull\n\n{"b": 2}\n')
    assert read_jsonl(p) == [{"a": 1}, {"b": 2}]


# ---- resolve_event_sources --------------------------------------------


@pytest.mark.parametrize("thread", [None, "t"])
def test_resolve_absent_claude_dir(tmp_path, thread):
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, thread)
    assert str(exc.value) == f".claude directory not found: {tmp_path / '.claude'}"


@pytest.mark.parametrize("thread", [None, "t"])
def test_resolve_claude_is_file(tmp_path, thread):
    (tmp_path / ".claude").write_text("x")
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, thread)
    assert str(exc.value) == f".claude directory not found: {tmp_path / '.claude'}"


def test_resolve_missing_thread_file(tmp_path):
    (tmp_path / ".claude").mkdir()
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, "ghost")
    assert str(exc.value) == f"Lifecycle file not found: {tmp_path / '.claude' / 'ghost.jsonl'}"


def test_resolve_no_candidate(tmp_path):
    d = tmp_path / ".claude"
    d.mkdir()
    (d / "claude_code_events.jsonl").write_text("")
    (d / "notes.txt").write_text("")
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path)
    assert str(exc.value) == f"No lifecycle candidate found in {d}"


def test_resolve_thread_given(tmp_path):
    d = tmp_path / ".claude"
    d.mkdir()
    (d / "a.jsonl").write_text("")
    assert resolve_event_sources(tmp_path, "a") == (d / "a.jsonl", d / "claude_code_events.jsonl")


@pytest.mark.parametrize("newest", ["a", "b"])
def test_resolve_picks_newest_candidate(tmp_path, newest):
    d = tmp_path / ".claude"
    d.mkdir()
    for name in ("a", "b"):
        (d / f"{name}.jsonl").write_text("")
    cli_file = d / "claude_code_events.jsonl"
    cli_file.write_text("")
    now = 1_900_000_000
    os.utime(d / f"{newest}.jsonl", (now, now))
    other = "b" if newest == "a" else "a"
    os.utime(d / f"{other}.jsonl", (now - 1000, now - 1000))
    os.utime(cli_file, (now + 1000, now + 1000))  # newest overall, but excluded
    lifecycle, cli_path = resolve_event_sources(tmp_path)
    assert lifecycle == d / f"{newest}.jsonl"
    assert cli_path == cli_file


def test_resolve_directory_candidate_raises_in_read(tmp_path):
    d = tmp_path / ".claude"
    d.mkdir()
    (d / "dir.jsonl").mkdir()
    lifecycle, _ = resolve_event_sources(tmp_path)
    assert lifecycle == d / "dir.jsonl"
    with pytest.raises(OSError):
        load_rollup(tmp_path)


def test_load_rollup_missing_cli_stream(tmp_path):
    shutil.copytree(FIXTURE, tmp_path / "p")
    (tmp_path / "p" / ".claude" / "claude_code_events.jsonl").unlink()
    rows = load_rollup(tmp_path / "p")
    assert [(r.tool_calls, r.errors, r.phases) for r in rows] == [(0, 0, 0)] * 3


# ---- Milestone 3: list_projects ------------------------------------------


def copy_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


def set_mtime(project: Path, when: float) -> None:
    for jsonl in (project / ".claude").glob("*.jsonl"):
        os.utime(jsonl, (when, when))


def test_list_projects_exports():
    assert delta_tui.list_projects is list_projects
    assert delta_tui.ProjectInfo is ProjectInfo


def test_list_projects_sample_root():
    found = {p.name: p for p in list_projects(SAMPLE_ROOT)}
    assert set(found) == {"alpha", "beta"}
    assert found["alpha"].milestones == 2
    assert found["alpha"].latest_status == "complete"
    assert found["beta"].milestones == 1
    assert found["beta"].latest_status == ""
    assert found["alpha"].path == SAMPLE_ROOT / "alpha"
    assert isinstance(found["alpha"].modified, float)
    assert found["alpha"].modified > 0


@pytest.mark.parametrize("newer", ["alpha", "beta"])
def test_list_projects_sorts_newest_first(tmp_path, newer):
    root = copy_root(tmp_path)
    older = "beta" if newer == "alpha" else "alpha"
    set_mtime(root / older, 1_000_000_000.0)
    set_mtime(root / newer, 1_500_000_000.0)
    assert [p.name for p in list_projects(root)] == [newer, older]


def test_list_projects_read_only():
    before = snapshot(SAMPLE_ROOT)
    list_projects(SAMPLE_ROOT)
    assert snapshot(SAMPLE_ROOT) == before


def test_list_projects_unlistable_subdir_skipped(tmp_path):
    root = copy_root(tmp_path)
    locked = root / "locked"
    (locked / ".claude").mkdir(parents=True)
    locked.chmod(0)
    try:
        if os.access(locked / ".claude", os.R_OK):  # e.g. running as root
            pytest.skip("permissions not enforced")
        assert sorted(p.name for p in list_projects(root)) == ["alpha", "beta"]
    finally:
        locked.chmod(0o755)


def test_list_projects_tie_break_by_name(tmp_path):
    for name in ("zeta", "beta", "alpha", "gamma"):
        project = tmp_path / name
        (project / ".claude").mkdir(parents=True)
        stream = project / ".claude" / "t.jsonl"
        stream.write_text("")
        os.utime(stream, (1_000_000_000.0, 1_000_000_000.0))
    assert [p.name for p in list_projects(tmp_path)] == [
        "alpha",
        "beta",
        "gamma",
        "zeta",
    ]


def test_list_projects_empty_stream_project_sorts_last(tmp_path):
    root = copy_root(tmp_path)
    set_mtime(root / "alpha", 1_000.0)
    set_mtime(root / "beta", 2_000.0)
    (root / "aaa-empty" / ".claude").mkdir(parents=True)
    found = list_projects(root)
    assert [p.name for p in found] == ["beta", "alpha", "aaa-empty"]
    empty = found[-1]
    assert empty.modified == 0.0
    assert empty.milestones == 0
    assert empty.latest_status == ""


def test_list_projects_unreadable_lifecycle_stream(tmp_path):
    root = copy_root(tmp_path)
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    found = {p.name: p for p in list_projects(root)}
    assert set(found) == {"alpha", "beta", "gamma"}
    assert found["gamma"].milestones == 0
    assert found["gamma"].latest_status == ""
    assert found["alpha"].milestones == 2


def test_list_projects_interrupted_latest_status(tmp_path):
    project = tmp_path / "p"
    (project / ".claude").mkdir(parents=True)
    records = [start(1, 0), start(2, 5)]
    (project / ".claude" / "t.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in records)
    )
    (info,) = list_projects(tmp_path)
    assert (info.milestones, info.latest_status) == (2, "")


def test_list_projects_root_errors(tmp_path):
    with pytest.raises(OSError):
        list_projects(Path("/nonexistent/root"))
    a_file = tmp_path / "file.txt"
    a_file.write_text("x")
    with pytest.raises(OSError):
        list_projects(a_file)


# ---- Milestone 4: feed -----------------------------------------------------

from delta_tui.data import (  # noqa: E402
    FollowEvent,
    attribute_milestone,
    build_feed,
    load_feed,
)


def tool(s, name="Read", **extra):
    return cli("tool_use", s, tool_name=name, **extra)


def test_feed_exports():
    for name in ("FollowEvent", "attribute_milestone", "build_feed", "load_feed"):
        assert hasattr(delta_tui, name)
        assert name in delta_tui.__all__
    for name in ("MilestoneWindow", "build_rollup", "list_projects", "read_jsonl"):
        assert name in delta_tui.__all__
    assert not hasattr(delta_tui, "FeedScreen")


def test_followevent_defaults():
    event = FollowEvent(kind="stop", ts=T0, milestone=None)
    assert (event.label, event.phase, event.is_error) == ("", None, False)


def test_sample_run_feed_chronological_with_error_event():
    events = load_feed(FIXTURE)
    stamps = [e.ts for e in events]
    assert stamps == sorted(stamps)
    errors = [e for e in events if e.is_error]
    assert len(errors) == 1
    assert (errors[0].kind, errors[0].label, errors[0].milestone) == ("tool", "Edit", 1)
    kinds = [e.kind for e in events]
    assert kinds.count("milestone_start") == 3
    assert kinds.count("milestone_end") == 2
    assert kinds.count("prompt") == 2
    assert len(events) == 3 + 2 + 4 + 2 + 1  # starts, ends, tool_use, prompts, error


def test_feed_order_independent_of_file_order():
    early = [tool(5, "A")]
    late = [tool(50, "B")]
    lifecycle = [start(1, 0), end(1, 100)]
    first = build_feed(lifecycle, early + late)
    second = build_feed(lifecycle, late + early)
    assert [e.label for e in first if e.kind == "tool"] == ["A", "B"]
    assert [e.label for e in second if e.kind == "tool"] == ["A", "B"]


def test_successful_tool_result_emits_nothing():
    lifecycle = [start(1, 0), end(1, 100)]
    ok = cli("tool_result", 10, tool_name="Read")
    ok_false = cli("tool_result", 11, tool_name="Read", is_error=False)
    feed = build_feed(lifecycle, [ok, ok_false])
    assert [e.kind for e in feed] == ["milestone_start", "milestone_end"]


def test_prompt_phases_cap_at_three():
    lifecycle = [start(1, 0), end(1, 100)]
    prompts = [cli("user_prompt_submit", s) for s in (10, 20, 30, 40)]
    feed = build_feed(lifecycle, prompts)
    assert [e.phase for e in feed if e.kind == "prompt"] == [1, 2, 3, 3]


def test_prompt_ordinals_are_per_milestone():
    lifecycle = [start(1, 0), end(1, 50), start(2, 60), end(2, 100)]
    prompts = [cli("user_prompt_submit", s) for s in (10, 20, 70)]
    feed = build_feed(lifecycle, prompts)
    got = [(e.milestone, e.phase) for e in feed if e.kind == "prompt"]
    assert got == [(1, 1), (1, 2), (2, 1)]


def test_interrupted_attribution():
    lifecycle = [start(1, 0), start(2, 10), end(2, 30)]
    events = [tool(5, "In1"), tool(10, "AtStart2"), tool(20, "In2")]
    feed = build_feed(lifecycle, events)
    by_label = {e.label: e.milestone for e in feed if e.kind == "tool"}
    assert by_label == {"In1": 1, "AtStart2": 1, "In2": 2}
    start2 = [e for e in feed if e.kind == "milestone_start" and e.milestone == 2]
    assert len(start2) == 1


def test_lifecycle_events_use_own_milestone_index():
    lifecycle = [start(1, 0), start(2, 10), end(2, 30, status="failed")]
    feed = build_feed(lifecycle, [])
    got = [(e.kind, e.milestone, e.label) for e in feed]
    assert got == [
        ("milestone_start", 1, ""),
        ("milestone_start", 2, ""),
        ("milestone_end", 2, "failed"),
    ]


def test_lifecycle_records_skipped_per_windowing_rules():
    lifecycle = [
        start(1, 0),
        {"event_type": "MILESTONE_START", "milestone_index": 2},
        {"event_type": "MILESTONE_START", "milestone_index": 3, "timestamp": "nope"},
        {"event_type": "MILESTONE_END", "timestamp": ts(5), "status": "complete"},
    ]
    feed = build_feed(lifecycle, [])
    assert [(e.kind, e.milestone) for e in feed] == [("milestone_start", 1)]


def test_unattributed_event_has_no_milestone():
    feed = build_feed([start(1, 10), end(1, 20)], [tool(100)])
    assert [e.milestone for e in feed if e.kind == "tool"] == [None]


def test_attribute_milestone_open_window_and_miss():
    windows = milestone_windows([start(1, 10)])
    assert attribute_milestone(T0 + timedelta(seconds=5), windows) is None
    assert attribute_milestone(T0 + timedelta(seconds=10), windows) == 1
    assert attribute_milestone(T0 + timedelta(seconds=9999), windows) == 1
    assert attribute_milestone(T0, []) is None


def test_foreman_session_handling():
    lifecycle = [start(1, 0), end(1, 100)]
    on = tool(10, "Kept", foreman_session=True)
    off = [
        tool(11, "Dropped", foreman_session=False),
        cli("tool_result", 12, tool_name="Dropped", is_error=True, foreman_session=False),
        cli("user_prompt_submit", 13, foreman_session=False),
        cli("stop", 14, foreman_session=False),
    ]
    feed = build_feed(lifecycle, [on] + off)
    middle = [e for e in feed if e.kind not in ("milestone_start", "milestone_end")]
    assert [(e.kind, e.label) for e in middle] == [("tool", "Kept")]

    bare = []
    for record in [on] + off:
        record = dict(record)
        record.pop("foreman_session")
        bare.append(record)
    feed = build_feed(lifecycle, bare)
    middle = [e for e in feed if e.kind not in ("milestone_start", "milestone_end")]
    assert [e.kind for e in middle] == ["tool", "tool", "tool", "prompt", "stop"]
    assert middle[2].is_error is True


def test_foreign_prompt_takes_no_ordinal():
    lifecycle = [start(1, 0), end(1, 100)]
    records = [
        cli("user_prompt_submit", 5, foreman_session=False),
        cli("user_prompt_submit", 6),
    ]
    feed = build_feed(lifecycle, records)
    assert [e.phase for e in feed if e.kind == "prompt"] == [1]


def test_unparseable_timestamp_emits_nothing():
    bad = {"type": "tool_use", "tool_name": "X", "timestamp": "not-a-time"}
    missing = {"type": "tool_use", "tool_name": "Y"}
    feed = build_feed([start(1, 0)], [bad, missing])
    assert [e.kind for e in feed] == ["milestone_start"]


def test_camelcase_tool_name_gives_empty_label():
    lifecycle = [start(1, 0), end(1, 100)]
    records = [
        cli("tool_use", 5, toolName="Camel"),
        cli("tool_result", 6, toolName="Camel", is_error=True),
    ]
    feed = build_feed(lifecycle, records)
    tools = [e for e in feed if e.kind == "tool"]
    assert [e.label for e in tools] == ["", ""]
    assert [e.is_error for e in tools] == [False, True]


def test_camelcase_iserror_not_an_error():
    lifecycle = [start(1, 0), end(1, 100)]
    record = cli("tool_result", 5, tool_name="Edit", isError=True)
    assert [e.kind for e in build_feed(lifecycle, [record])] == [
        "milestone_start",
        "milestone_end",
    ]
    rollup = build_rollup(lifecycle, [record])
    assert rollup[0].errors == 0
    real = cli("tool_result", 5, tool_name="Edit", is_error=True)
    assert build_rollup(lifecycle, [real])[0].errors == 1


def test_stop_event():
    feed = build_feed([start(1, 0)], [cli("stop", 5)])
    assert [(e.kind, e.milestone) for e in feed] == [("milestone_start", 1), ("stop", 1)]


def test_load_feed_is_read_only(tmp_path):
    before = snapshot(FIXTURE)
    load_feed(FIXTURE)
    assert snapshot(FIXTURE) == before


def test_load_feed_missing_claude_dir_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path)


def test_load_feed_thread(tmp_path):
    assert len(load_feed(FIXTURE, "sample-thread")) == len(load_feed(FIXTURE))
    with pytest.raises(FileNotFoundError):
        load_feed(FIXTURE, "nope")
