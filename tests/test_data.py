import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

import delta_tui
from delta_tui.data import (
    FollowEvent,
    attribute_milestone,
    build_feed,
    load_feed,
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

FIXTURE_RUN = Path(__file__).parent / "fixtures" / "sample_run"


def _ts(second: int) -> str:
    return f"2026-08-29T10:00:{second:02d}Z"


def _dt(second: int) -> datetime:
    return datetime(2026, 8, 29, 10, 0, second, tzinfo=timezone.utc)


def _start(index, second):
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": _ts(second)}


def _end(index, second, status="complete", duration=5.0):
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "status": status,
        "duration_seconds": duration,
        "timestamp": _ts(second),
    }


def _tool_use(second, **extra):
    return {"type": "tool_use", "tool_name": "Read", "timestamp": _ts(second), **extra}


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _write_jsonl(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


# --- exports -------------------------------------------------------------

def test_export_registry_has_new_items():
    for name in (
        "MilestoneWindow",
        "MilestoneRollup",
        "read_jsonl",
        "resolve_event_sources",
        "milestone_windows",
        "build_rollup",
        "load_rollup",
    ):
        assert name in delta_tui.__all__
        assert hasattr(delta_tui, name)


def test_export_registry_keeps_prior_keys():
    # The pre-milestone registry held no entries; any entry present before must stay.
    prior: set[str] = set()
    assert prior <= set(delta_tui.__all__)


def test_dataclass_field_order():
    assert list(MilestoneWindow.__dataclass_fields__) == [
        "index", "start", "end", "status", "duration_s",
    ]
    assert list(MilestoneRollup.__dataclass_fields__) == [
        "index", "status", "duration_s", "tool_calls", "errors", "phases",
    ]


# --- fixture rollup ------------------------------------------------------

def test_fixture_rollup_matches_contract():
    rows = load_rollup(FIXTURE_RUN)
    assert rows == [
        MilestoneRollup(1, "complete", 42.5, 2, 1, 1),
        MilestoneRollup(2, "complete", 63.0, 1, 0, 1),
        MilestoneRollup(3, "", None, 1, 0, 0),
    ]


def test_load_rollup_leaves_fixtures_unchanged():
    before = _snapshot(FIXTURE_RUN)
    assert before
    load_rollup(FIXTURE_RUN)
    load_rollup(FIXTURE_RUN, thread="sample-thread")
    assert _snapshot(FIXTURE_RUN) == before


# --- milestone_windows / build_rollup -----------------------------------

def test_interrupted_window_without_end():
    lifecycle = [_start(1, 0), _start(2, 10), _end(2, 30, duration=20.0)]
    cli = [_tool_use(5), _tool_use(15)]
    windows = milestone_windows(lifecycle)
    assert windows[0] == MilestoneWindow(1, _dt(0), _dt(10), "interrupted", None)
    assert windows[1] == MilestoneWindow(2, _dt(10), _dt(30), "complete", 20.0)
    rows = build_rollup(lifecycle, cli)
    assert [r.tool_calls for r in rows] == [1, 1]


def test_resumed_milestone():
    lifecycle = [_start(1, 0), _start(1, 10), _end(1, 30, duration=20.0)]
    cli = [_tool_use(5), _tool_use(15)]
    windows = milestone_windows(lifecycle)
    assert windows[0] == MilestoneWindow(1, _dt(0), _dt(10), "interrupted", None)
    assert windows[1] == MilestoneWindow(1, _dt(10), _dt(30), "complete", 20.0)
    rows = build_rollup(lifecycle, cli)
    assert [r.tool_calls for r in rows] == [1, 1]


def test_orphan_end_alone_yields_no_window():
    assert milestone_windows([_end(1, 5)]) == []


def test_orphan_end_after_interruption_is_discarded():
    lifecycle = [_start(1, 0), _start(2, 10), _end(2, 20, duration=10.0), _end(1, 30, duration=99.0)]
    windows = milestone_windows(lifecycle)
    assert len(windows) == 2
    assert windows[0] == MilestoneWindow(1, _dt(0), _dt(10), "interrupted", None)
    assert windows[1] == MilestoneWindow(2, _dt(10), _dt(20), "complete", 10.0)


def test_open_window_stays_open():
    windows = milestone_windows([_start(1, 0)])
    assert windows == [MilestoneWindow(1, _dt(0), None, "", None)]


def test_open_window_counts_events_after_start_only():
    rows = build_rollup([_start(1, 10)], [_tool_use(5), _tool_use(10), _tool_use(50)])
    assert rows[0].tool_calls == 2


def test_closed_window_bounds_inclusive():
    lifecycle = [_start(1, 10), _end(1, 20)]
    rows = build_rollup(lifecycle, [_tool_use(9), _tool_use(10), _tool_use(20), _tool_use(21)])
    assert rows[0].tool_calls == 2


def test_windows_sorted_by_start():
    lifecycle = [_start(1, 20), _start(2, 5)]
    # START 2 interrupts window 1, but window 1 starts later in time: sort is by start.
    windows = milestone_windows(lifecycle)
    assert [w.start for w in windows] == sorted(w.start for w in windows)
    assert [w.index for w in windows] == [2, 1]


def test_lifecycle_records_missing_fields_skipped():
    lifecycle = [
        {"event_type": "MILESTONE_START", "milestone_index": 1},
        {"event_type": "MILESTONE_START", "timestamp": _ts(0)},
        _start(2, 3),
    ]
    assert [w.index for w in milestone_windows(lifecycle)] == [2]


def test_unparseable_timestamps_resilience():
    bad_start = {"event_type": "MILESTONE_START", "milestone_index": 1, "timestamp": "not-a-time"}
    assert milestone_windows([bad_start]) == []
    rows = build_rollup([_start(1, 0)], [_tool_use(5), {"type": "tool_use", "timestamp": "not-a-time"}])
    assert rows[0].tool_calls == 1


def test_timestamp_parsing_naive_and_offset():
    naive = {"event_type": "MILESTONE_START", "milestone_index": 1, "timestamp": "2026-08-29T10:00:00"}
    offset = {"event_type": "MILESTONE_START", "milestone_index": 2, "timestamp": "2026-08-29T12:00:05+02:00"}
    windows = milestone_windows([naive, offset])
    assert windows[0].start == _dt(0)
    assert windows[1].start == _dt(5)


def test_event_type_counting_and_camelcase_ignored():
    lifecycle = [_start(1, 0)]
    cli = [
        _tool_use(1),
        {"type": "tool_result", "tool_name": "Edit", "is_error": True, "timestamp": _ts(2)},
        {"type": "tool_result", "tool_name": "Edit", "is_error": False, "timestamp": _ts(3)},
        {"type": "tool_result", "toolName": "Edit", "isError": True, "timestamp": _ts(4)},
        {"type": "tool_result", "timestamp": _ts(5)},
        {"type": "tool_use", "toolName": "Bash", "timestamp": _ts(6)},
        {"type": "user_prompt_submit", "timestamp": _ts(7)},
        {"type": "stop", "timestamp": _ts(8)},
    ]
    row = build_rollup(lifecycle, cli)[0]
    assert (row.tool_calls, row.errors, row.phases) == (2, 1, 1)


def test_camelcase_only_error_not_counted():
    cli = [{"type": "tool_result", "isError": True, "timestamp": _ts(1)}]
    assert build_rollup([_start(1, 0)], cli)[0].errors == 0


# --- read_jsonl ----------------------------------------------------------

def test_read_jsonl_missing_returns_empty(tmp_path):
    assert read_jsonl(tmp_path / "nope.jsonl") == []


def test_read_jsonl_directory_raises(tmp_path):
    with pytest.raises(OSError):
        read_jsonl(tmp_path)


def test_read_jsonl_bad_bytes_and_lines(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_bytes(
        b'{"a": 1}\n'
        b"not json\n"
        b"[1, 2]\n"
        b'"str"\n'
        b"\n"
        b'{"name": "bad\xff\xfebyte"}\n'
        b"\xff\xfe{broken\n"
        b'{"b": 2}\n'
    )
    records = read_jsonl(path)
    assert records == [{"a": 1}, {"name": "bad��byte"}, {"b": 2}]


# --- resolve_event_sources ----------------------------------------------

def test_resolve_missing_claude_dir(tmp_path):
    claude_dir = tmp_path / ".claude"
    expected = f".claude directory not found: {claude_dir}"
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path)
    assert str(exc.value) == expected
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, thread="t")
    assert str(exc.value) == expected


def test_resolve_claude_is_regular_file(tmp_path):
    claude_dir = tmp_path / ".claude"
    claude_dir.write_text("not a dir")
    expected = f".claude directory not found: {claude_dir}"
    for thread in (None, "t"):
        with pytest.raises(FileNotFoundError) as exc:
            resolve_event_sources(tmp_path, thread=thread)
        assert str(exc.value) == expected


def test_resolve_missing_thread_file(tmp_path):
    (tmp_path / ".claude").mkdir()
    lifecycle_path = tmp_path / ".claude" / "t.jsonl"
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path, thread="t")
    assert str(exc.value) == f"Lifecycle file not found: {lifecycle_path}"


def test_resolve_no_candidates(tmp_path):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / "claude_code_events.jsonl").write_text("")
    (claude_dir / "notes.txt").write_text("")
    with pytest.raises(FileNotFoundError) as exc:
        resolve_event_sources(tmp_path)
    assert str(exc.value) == f"No lifecycle candidate found in {claude_dir}"


def test_resolve_explicit_thread(tmp_path):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / "t.jsonl").write_text("")
    lifecycle, cli = resolve_event_sources(tmp_path, thread="t")
    assert lifecycle == claude_dir / "t.jsonl"
    assert cli == claude_dir / "claude_code_events.jsonl"


@pytest.mark.parametrize("newest", ["a", "b"])
def test_resolve_picks_newest_by_mtime(tmp_path, newest):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    for name in ("a", "b"):
        (claude_dir / f"{name}.jsonl").write_text("")
    events = claude_dir / "claude_code_events.jsonl"
    events.write_text("")
    os.utime(claude_dir / f"{newest}.jsonl", (2_000_000_000, 2_000_000_000))
    other = "b" if newest == "a" else "a"
    os.utime(claude_dir / f"{other}.jsonl", (1_000_000_000, 1_000_000_000))
    os.utime(events, (3_000_000_000, 3_000_000_000))  # newest overall, but excluded
    lifecycle, cli = resolve_event_sources(tmp_path)
    assert lifecycle == claude_dir / f"{newest}.jsonl"
    assert cli == events


def test_resolve_directory_candidate_propagates_oserror(tmp_path):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / "old.jsonl").write_text("")
    (claude_dir / "dir.jsonl").mkdir()
    os.utime(claude_dir / "old.jsonl", (1_000_000_000, 1_000_000_000))
    os.utime(claude_dir / "dir.jsonl", (2_000_000_000, 2_000_000_000))
    lifecycle, _ = resolve_event_sources(tmp_path)
    assert lifecycle == claude_dir / "dir.jsonl"
    with pytest.raises(OSError):
        load_rollup(tmp_path)


# --- load_rollup on a copy ----------------------------------------------

def test_load_rollup_picks_newest_thread_in_copy(tmp_path):
    project = tmp_path / "proj"
    shutil.copytree(FIXTURE_RUN, project)
    claude_dir = project / ".claude"
    newer = claude_dir / "newer.jsonl"
    _write_jsonl(newer, [_start(7, 0), _end(7, 9, duration=9.0)])
    os.utime(claude_dir / "sample-thread.jsonl", (1_000_000_000, 1_000_000_000))
    os.utime(newer, (2_000_000_000, 2_000_000_000))
    assert [r.index for r in load_rollup(project)] == [7]
    # reversed: the fixture thread is now the newest
    os.utime(claude_dir / "sample-thread.jsonl", (3_000_000_000, 3_000_000_000))
    assert [r.index for r in load_rollup(project)] == [1, 2, 3]


def test_load_rollup_missing_cli_events_yields_zero_counts(tmp_path):
    _write_jsonl(tmp_path / ".claude" / "t.jsonl", [_start(1, 0), _end(1, 5)])
    rows = load_rollup(tmp_path)
    assert rows == [MilestoneRollup(1, "complete", 5.0, 0, 0, 0)]


# ---------------------------------------------------------------- Milestone 3: list_projects

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


def _tree_snapshot(root: Path) -> dict[str, tuple[str, int]]:
    return {
        str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _write_lifecycle(project: Path, records) -> Path:
    path = project / ".claude" / "thread.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _copy_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


def test_list_projects_discovers_and_fills_from_rollup():
    projects = {p.name: p for p in list_projects(SAMPLE_ROOT)}
    assert set(projects) == {"alpha", "beta"}  # notaproject has no .claude/
    assert isinstance(projects["alpha"], ProjectInfo)
    assert projects["alpha"].path == SAMPLE_ROOT / "alpha"
    assert (projects["alpha"].milestones, projects["alpha"].latest_status) == (2, "complete")
    assert (projects["beta"].milestones, projects["beta"].latest_status) == (1, "")


def test_list_projects_exported():
    assert delta_tui.list_projects is list_projects
    assert delta_tui.ProjectInfo is ProjectInfo
    for name in ("MilestoneWindow", "MilestoneRollup", "read_jsonl", "resolve_event_sources",
                 "milestone_windows", "build_rollup", "load_rollup"):
        assert name in delta_tui.__all__


@pytest.mark.parametrize("newest", ["alpha", "beta"])
def test_list_projects_sorted_newest_first(tmp_path, newest):
    root = _copy_root(tmp_path)
    older = "beta" if newest == "alpha" else "alpha"
    for name, when in ((newest, 2_000_000), (older, 1_000_000)):
        for f in (root / name / ".claude").glob("*.jsonl"):
            os.utime(f, (when, when))
    names = [p.name for p in list_projects(root)]
    assert names == [newest, older]
    assert list_projects(root)[0].modified == 2_000_000


def test_list_projects_modified_uses_newest_jsonl(tmp_path):
    root = _copy_root(tmp_path)
    claude = root / "alpha" / ".claude"
    os.utime(claude / "alpha-thread.jsonl", (1_000_000, 1_000_000))
    os.utime(claude / "claude_code_events.jsonl", (3_000_000, 3_000_000))
    info = next(p for p in list_projects(root) if p.name == "alpha")
    assert info.modified == 3_000_000


def test_list_projects_is_read_only(tmp_path):
    root = _copy_root(tmp_path)
    before = _tree_snapshot(root)
    dirs_before = sorted(str(p.relative_to(root)) for p in root.rglob("*"))
    list_projects(root)
    assert _tree_snapshot(root) == before
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*")) == dirs_before
    fixture_before = _tree_snapshot(SAMPLE_ROOT)
    list_projects(SAMPLE_ROOT)
    assert _tree_snapshot(SAMPLE_ROOT) == fixture_before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_list_projects_skips_unstattable_subdirectory(tmp_path):
    root = _copy_root(tmp_path)
    locked = root / "locked"
    (locked / ".claude").mkdir(parents=True)
    locked.chmod(0o000)
    try:
        names = [p.name for p in list_projects(root)]
    finally:
        locked.chmod(0o755)
    assert sorted(names) == ["alpha", "beta"]


def test_list_projects_ties_break_alphabetically(tmp_path):
    for name in ("zeta", "beta", "alpha", "gamma"):
        _write_lifecycle(tmp_path / name, [_start(1, 0)])
        os.utime(tmp_path / name / ".claude" / "thread.jsonl", (1_000_000, 1_000_000))
    assert [p.name for p in list_projects(tmp_path)] == ["alpha", "beta", "gamma", "zeta"]


def test_list_projects_no_stream_sorts_last(tmp_path):
    (tmp_path / "aaa" / ".claude").mkdir(parents=True)  # alphabetically first, no stream
    _write_lifecycle(tmp_path / "zzz", [_start(1, 0)])
    projects = list_projects(tmp_path)
    assert [p.name for p in projects] == ["zzz", "aaa"]
    assert projects[1].modified == 0.0
    assert projects[1].milestones == 0 and projects[1].latest_status == ""
    assert projects[0].modified > 0.0


def test_list_projects_unreadable_lifecycle_degrades_one_project(tmp_path):
    root = _copy_root(tmp_path)
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    projects = {p.name: p for p in list_projects(root)}
    assert set(projects) == {"alpha", "beta", "gamma"}
    assert (projects["gamma"].milestones, projects["gamma"].latest_status) == (0, "")
    assert projects["alpha"].milestones == 2 and projects["beta"].milestones == 1


def test_list_projects_missing_root_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        list_projects(tmp_path / "missing")


def test_list_projects_empty_root(tmp_path):
    assert list_projects(tmp_path) == []


# --- feed ------------------------------------------------------------------

def _snapshot_files(root: Path) -> dict[str, tuple[str, int]]:
    return {
        str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _tool(second, name="Read"):
    return {"type": "tool_use", "tool_name": name, "timestamp": _ts(second)}


def _prompt(second):
    return {"type": "user_prompt_submit", "timestamp": _ts(second)}


def test_feed_exports_added_and_prior_kept():
    for name in ("FollowEvent", "attribute_milestone", "build_feed", "load_feed",
                 "MilestoneWindow", "MilestoneRollup", "ProjectInfo", "read_jsonl",
                 "resolve_event_sources", "milestone_windows", "build_rollup",
                 "load_rollup", "list_projects"):
        assert name in delta_tui.__all__
        assert hasattr(delta_tui, name)


def test_follow_event_fields_and_defaults():
    assert list(FollowEvent.__dataclass_fields__) == [
        "kind", "ts", "milestone", "label", "phase", "is_error",
    ]
    event = FollowEvent(kind="stop", ts=_dt(1), milestone=None)
    assert (event.label, event.phase, event.is_error) == ("", None, False)


def test_fixture_feed_is_chronological_with_one_error():
    events = load_feed(FIXTURE_RUN)
    stamps = [e.ts for e in events]
    assert stamps == sorted(stamps)
    assert len(events) == 12
    errors = [e for e in events if e.is_error]
    assert len(errors) == 1
    assert (errors[0].kind, errors[0].label, errors[0].milestone) == ("tool", "Edit", 1)
    ends = [e for e in events if e.kind == "milestone_end"]
    assert [(e.milestone, e.label) for e in ends] == [(1, "complete"), (2, "complete")]
    starts = [e for e in events if e.kind == "milestone_start"]
    assert [e.milestone for e in starts] == [1, 2, 3]
    assert all(e.label == "" for e in starts)


def test_feed_orders_when_decisive_item_is_either_file_position():
    lifecycle = [_start(1, 0), _end(1, 30)]
    early_last = build_feed(lifecycle, [_tool(20, "B"), _tool(5, "A")])
    early_first = build_feed(lifecycle, [_tool(5, "A"), _tool(20, "B")])
    for events in (early_last, early_first):
        assert [e.label for e in events if e.kind == "tool"] == ["A", "B"]


def test_successful_tool_result_emits_nothing():
    cli = [
        {"type": "tool_result", "tool_name": "Read", "is_error": False, "timestamp": _ts(2)},
        {"type": "tool_result", "tool_name": "Read", "timestamp": _ts(3)},
    ]
    assert build_feed([_start(1, 0)], cli) == [FollowEvent("milestone_start", _dt(0), 1)]
    cli.append({"type": "tool_result", "tool_name": "Read", "is_error": True, "timestamp": _ts(4)})
    assert len(build_feed([_start(1, 0)], cli)) == 2  # the same builder does emit a failing one


def test_four_prompts_in_one_window_phase_capped():
    cli = [_prompt(s) for s in (1, 2, 3, 4)]
    events = build_feed([_start(1, 0), _end(1, 9)], cli)
    assert [e.phase for e in events if e.kind == "prompt"] == [1, 2, 3, 3]


def test_prompt_ordinals_are_per_milestone_and_follow_time():
    lifecycle = [_start(1, 0), _end(1, 9), _start(2, 10), _end(2, 19)]
    cli = [_prompt(12), _prompt(2), _prompt(1), _prompt(11)]  # file order != time order
    prompts = [e for e in build_feed(lifecycle, cli) if e.kind == "prompt"]
    assert [(e.milestone, e.phase) for e in prompts] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert [e.ts for e in prompts] == [_dt(1), _dt(2), _dt(11), _dt(12)]


def test_unattributed_prompt_has_no_milestone():
    events = build_feed([_start(1, 10), _end(1, 20)], [_prompt(1)])
    prompt = next(e for e in events if e.kind == "prompt")
    assert prompt.milestone is None


def test_interrupted_boundary_tool_goes_to_first_window():
    lifecycle = [_start(1, 0), _start(2, 10), _end(2, 20)]
    cli = [_tool(5, "a"), _tool(10, "edge"), _tool(15, "b")]
    events = build_feed(lifecycle, cli)
    by_label = {e.label: e.milestone for e in events if e.kind == "tool"}
    assert by_label == {"a": 1, "edge": 1, "b": 2}
    start2 = [e for e in events if e.kind == "milestone_start" and e.ts == _dt(10)]
    assert [e.milestone for e in start2] == [2]


def test_same_index_restart_attributes_to_that_index():
    lifecycle = [_start(1, 0), _start(1, 10), _end(1, 20)]
    events = build_feed(lifecycle, [_tool(15, "inside")])
    assert next(e for e in events if e.kind == "tool").milestone == 1


def test_attribute_milestone_bounds_and_open_window():
    windows = milestone_windows([_start(1, 0), _end(1, 5), _start(2, 8)])
    assert attribute_milestone(_dt(0), windows) == 1
    assert attribute_milestone(_dt(5), windows) == 1
    assert attribute_milestone(_dt(6), windows) is None
    assert attribute_milestone(_dt(8), windows) == 2
    assert attribute_milestone(_dt(59), windows) == 2  # open window has no upper bound
    assert attribute_milestone(_dt(0), []) is None


def test_milestone_records_use_own_index_and_skip_unusable():
    lifecycle = [
        _start(1, 0),
        {"event_type": "MILESTONE_START", "milestone_index": 2},  # no timestamp
        {"event_type": "MILESTONE_START", "timestamp": _ts(3)},  # no index
        _end(1, 9, status="failed"),
    ]
    events = build_feed(lifecycle, [])
    assert [(e.kind, e.milestone, e.label) for e in events] == [
        ("milestone_start", 1, ""),
        ("milestone_end", 1, "failed"),
    ]


def test_not_a_time_cli_event_emits_nothing():
    cli = [{"type": "tool_use", "tool_name": "Read", "timestamp": "not-a-time"},
           {"type": "stop"}]
    assert build_feed([_start(1, 0)], cli) == [FollowEvent("milestone_start", _dt(0), 1)]


def test_stop_event_is_attributed():
    events = build_feed([_start(1, 0)], [{"type": "stop", "timestamp": _ts(4)}])
    stop = events[-1]
    assert (stop.kind, stop.milestone, stop.label, stop.phase) == ("stop", 1, "", None)


def test_tool_labels_use_snake_case_only():
    lifecycle = [_start(1, 0)]
    cli = [
        {"type": "tool_use", "tool_name": "Read", "timestamp": _ts(1)},
        {"type": "tool_use", "toolName": "Bash", "timestamp": _ts(2)},
        {"type": "tool_use", "timestamp": _ts(3)},
        {"type": "tool_result", "tool_name": "Edit", "is_error": True, "timestamp": _ts(4)},
        {"type": "tool_result", "toolName": "Edit", "is_error": True, "timestamp": _ts(5)},
        {"type": "tool_result", "tool_name": "Edit", "isError": True, "timestamp": _ts(6)},
    ]
    tools = [e for e in build_feed(lifecycle, cli) if e.kind == "tool"]
    assert [(e.label, e.is_error) for e in tools] == [
        ("Read", False), ("", False), ("", False), ("Edit", True), ("", True),
    ]


def test_load_feed_leaves_fixture_unchanged():
    before = _snapshot_files(FIXTURE_RUN)
    load_feed(FIXTURE_RUN)
    assert _snapshot_files(FIXTURE_RUN) == before


def test_load_feed_missing_claude_dir_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_feed(tmp_path)


def test_load_feed_thread_selects_lifecycle(tmp_path):
    _write_jsonl(tmp_path / ".claude" / "chosen.jsonl", [_start(1, 0), _end(1, 3)])
    _write_jsonl(tmp_path / ".claude" / "other.jsonl", [_start(7, 0)])
    events = load_feed(tmp_path, thread="chosen")
    assert [e.milestone for e in events] == [1, 1]
