import hashlib
import inspect
import json
import os
import shutil
from pathlib import Path

import pytest
from textual.coordinate import Coordinate
from textual.widgets import DataTable

from delta_tui.app import (
    DeltaTuiApp,
    FeedScreen,
    RollupScreen,
    SelectionScreen,
    _restore_cursor,
    build_app,
    main,
    parse_arguments,
)

FIXTURE_RUN = Path(__file__).parent / "fixtures" / "sample_run"


def _ts(second: int) -> str:
    return f"2026-08-29T10:00:{second:02d}Z"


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


def _write_lifecycle(project: Path, records, name="thread.jsonl", mode="w") -> Path:
    path = project / ".claude" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in records))
    return path


def _rows(app) -> list[tuple]:
    table = app.screen.query_one("#rollup", DataTable)
    return [tuple(table.get_row_at(i)) for i in range(table.row_count)]


EXPECTED_FIXTURE_ROWS = [
    ("1", "complete", "42.5s", "2", "1", "1"),
    ("2", "complete", "63.0s", "1", "0", "1"),
    ("3", "(open)", "-", "1", "0", "0"),
]


async def test_mount_row_count():
    app = DeltaTuiApp(FIXTURE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.query_one("#rollup", DataTable).row_count == 3


async def test_row_values():
    app = DeltaTuiApp(FIXTURE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app) == EXPECTED_FIXTURE_ROWS


async def test_columns():
    app = DeltaTuiApp(FIXTURE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#rollup", DataTable)
        labels = [str(c.label) for c in table.columns.values()]
        assert labels == ["M#", "Status", "Duration", "Tools", "Errors", "Phases"]


async def test_refresh_is_idempotent():
    app = DeltaTuiApp(FIXTURE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
        assert _rows(app) == EXPECTED_FIXTURE_ROWS


async def test_refresh_picks_up_appended_end(tmp_path):
    lifecycle = _write_lifecycle(tmp_path, [_start(1, 0)])
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app) == [("1", "(open)", "-", "0", "0", "0")]
        with open(lifecycle, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_end(1, 7, duration=7.25)) + "\n")
        await pilot.press("r")
        await pilot.pause()
        assert _rows(app) == [("1", "complete", "7.2s", "0", "0", "0")]


async def test_q_reaches_app_action_quit(monkeypatch):
    app = DeltaTuiApp(FIXTURE_RUN)
    calls = []

    async def spy():
        calls.append(True)

    async with app.run_test() as pilot:
        await pilot.pause()
        monkeypatch.setattr(app, "action_quit", spy)
        await pilot.press("q")
        await pilot.pause()
    assert calls == [True]


def test_bindings_declared():
    assert ("r", "refresh", "Refresh") in RollupScreen.BINDINGS
    assert ("q", "app.quit", "Quit") in RollupScreen.BINDINGS


async def test_missing_claude_dir_shows_explanatory_row(tmp_path):
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app) == [("-", f".claude directory not found: {tmp_path / '.claude'}", "-", "-", "-", "-")]
        # a refresh on the degraded screen does not crash or duplicate the row
        await pilot.press("r")
        await pilot.pause()
        assert len(_rows(app)) == 1


async def test_unreadable_lifecycle_degrades(tmp_path):
    # a directory named like a lifecycle file makes open() raise a non-FileNotFound OSError
    (tmp_path / ".claude" / "thread.jsonl").mkdir(parents=True)
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = _rows(app)
        assert len(rows) == 1
        assert rows[0][0] == "-" and rows[0][2:] == ("-", "-", "-", "-")
        assert str(tmp_path / ".claude" / "thread.jsonl") in rows[0][1]


async def test_interrupted_window_rendering(tmp_path):
    _write_lifecycle(tmp_path, [_start(1, 0), _start(2, 10), _end(2, 20, duration=10.0)])
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = _rows(app)
        assert len(rows) == 2
        assert rows[0][:3] == ("1", "interrupted", "-")
        assert rows[1][:3] == ("2", "complete", "10.0s")


async def test_complete_window_with_none_duration(tmp_path):
    record = _end(1, 5)
    del record["duration_seconds"]
    _write_lifecycle(tmp_path, [_start(1, 0), record])
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app)[0][:3] == ("1", "complete", "-")


async def test_cursor_affordance():
    app = DeltaTuiApp(FIXTURE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.screen.query_one("#rollup", DataTable).cursor_type == "none"


async def test_thread_is_passed_to_screen(tmp_path):
    # the unselected file is newest by mtime, so only an explicit thread picks the other one
    chosen = _write_lifecycle(tmp_path, [_start(1, 0), _end(1, 3, duration=3.0)], name="chosen.jsonl")
    other = _write_lifecycle(tmp_path, [_start(1, 0)], name="other.jsonl")
    os.utime(chosen, (1_000_000, 1_000_000))
    os.utime(other, (2_000_000, 2_000_000))
    app = DeltaTuiApp(tmp_path, thread="chosen")
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.screen.thread == "chosen"
        assert _rows(app) == [("1", "complete", "3.0s", "0", "0", "0")]
    default_app = DeltaTuiApp(tmp_path)
    async with default_app.run_test() as pilot:
        await pilot.pause()
        assert _rows(default_app) == [("1", "(open)", "-", "0", "0", "0")]


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


async def test_app_leaves_project_files_unchanged(tmp_path):
    project = tmp_path / "copy"
    shutil.copytree(FIXTURE_RUN, project)
    before = _snapshot(project)
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
    assert _snapshot(project) == before


def test_parse_arguments_defaults():
    args = parse_arguments([])
    assert args.project is None
    assert args.thread is None


def test_parse_arguments_overrides():
    args = parse_arguments(["--project", "/some/where", "--thread", "abc"])
    assert args.project == "/some/where"
    assert args.thread == "abc"


def test_build_app_resolves_paths():
    app = build_app(["--project", "/some/where", "--thread", "abc"])
    assert isinstance(app, DeltaTuiApp)
    assert app.project_dir == Path("/some/where")
    assert isinstance(app.project_dir, Path)
    assert app.thread == "abc"
    default = build_app([])
    assert default.project_dir is None
    assert default.thread is None


def test_main_is_sync_and_returns_zero(monkeypatch):
    assert not inspect.iscoroutinefunction(main)
    ran = []
    monkeypatch.setattr(DeltaTuiApp, "run", lambda self, *a, **k: ran.append(self))
    assert main(["--project", "/x"]) == 0
    assert len(ran) == 1 and ran[0].project_dir == Path("/x")


def test_app_title():
    assert DeltaTuiApp.TITLE == "Delta TUI"


# ---------------------------------------------------------------- Milestone 3: project browser

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


def _projects(app) -> list[tuple]:
    table = app.screen.query_one("#projects", DataTable)
    return [tuple(table.get_row_at(i)) for i in range(table.row_count)]


def _browser(root: Path):
    return build_app(["--root", str(root), "--refresh-interval", "0"])


def _row_of(app, name: str) -> int:
    table = app.screen.query_one("#projects", DataTable)
    return next(i for i in range(table.row_count) if table.get_row_at(i)[0] == name)


def _copy_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


async def test_browser_lists_projects():
    app = _browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        table = app.screen.query_one("#projects", DataTable)
        assert table.cursor_type == "row"
        assert [str(c.label) for c in table.columns.values()] == ["Project", "Milestones", "Status"]
        assert sorted(r[0] for r in _projects(app)) == ["alpha", "beta"]


async def test_browser_status_cells():
    app = _browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = {r[0]: r for r in _projects(app)}
        assert rows["alpha"] == ("alpha", "2", "complete")
        assert rows["beta"] == ("beta", "1", "(open)")


async def test_browser_empty_root(tmp_path):
    app = _browser(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _projects(app) == [(f"(no projects under {tmp_path})", "-", "-")]


async def test_browser_missing_root(tmp_path):
    root = tmp_path / "does-not-exist"
    app = _browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _projects(app) == [(f"(cannot list {root})", "-", "-")]
        await pilot.press("r")
        await pilot.pause()
        assert len(_projects(app)) == 1


async def test_browser_unreadable_project_degrades(tmp_path):
    root = _copy_root(tmp_path)
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    app = _browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = {r[0]: r for r in _projects(app)}
        assert set(rows) == {"alpha", "beta", "gamma"}
        assert rows["gamma"] == ("gamma", "0", "(none)")
        app.screen.query_one("#projects", DataTable).move_cursor(row=_row_of(app, "gamma"))
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        rows = _rows(app)
        assert len(rows) == 1 and rows[0][0] == "-"


async def test_browser_streamless_project_status(tmp_path):
    root = _copy_root(tmp_path)
    (root / "empty" / ".claude").mkdir(parents=True)
    app = _browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = {r[0]: r for r in _projects(app)}
        assert rows["empty"] == ("empty", "0", "(none)")


async def test_row_drill_in_and_back_restores_cursor():
    app = _browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        browser = app.screen
        table = browser.query_one("#projects", DataTable)
        target = _row_of(app, "beta") if _row_of(app, "beta") != 0 else 1
        table.move_cursor(row=target)
        name = table.get_row_at(target)[0]
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == SAMPLE_ROOT / name
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is browser
        assert browser.query_one("#projects", DataTable).cursor_coordinate.row == target


async def test_back_is_enabled_when_opened_from_browser():
    app = _browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.check_action("back", ()) is True
        assert app.screen.check_action("refresh", ()) is True


async def test_empty_row_enter_pushes_nothing(tmp_path):
    app = _browser(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        browser = app.screen
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is browser
        assert isinstance(app.screen, SelectionScreen)


async def test_cannot_list_row_enter_pushes_nothing(tmp_path):
    app = _browser(tmp_path / "missing")
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)


async def test_project_mode_escape_is_disabled():
    app = build_app(["--project", str(FIXTURE_RUN)])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.check_action("back", ()) is False
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)


async def test_q_reaches_action_quit_on_selection_screen(monkeypatch):
    app = _browser(SAMPLE_ROOT)
    calls = []

    async def spy():
        calls.append(True)

    async with app.run_test() as pilot:
        await pilot.pause()
        monkeypatch.setattr(app, "action_quit", spy)
        await pilot.press("q")
        await pilot.pause()
    assert calls == [True]


async def test_cursor_preserved_across_load():
    app = _browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        table.move_cursor(row=1)
        app.screen._load()
        await pilot.pause()
        assert table.cursor_coordinate.row == 1
        await pilot.press("r")
        await pilot.pause()
        assert table.cursor_coordinate.row == 1


async def test_cursor_clamps_when_rows_shrink(tmp_path):
    root = _copy_root(tmp_path)
    app = _browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        table.move_cursor(row=1)
        shutil.rmtree(root / "alpha")
        shutil.rmtree(root / "beta")
        app.screen._load()
        await pilot.pause()
        assert table.row_count == 1
        assert table.cursor_coordinate.row == 0


async def test_restore_cursor_helper():
    app = _browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        _restore_cursor(table, Coordinate(99, 0))  # stale index past the end clamps
        assert table.cursor_coordinate.row == table.row_count - 1
        _restore_cursor(table, Coordinate(0, 0))
        assert table.cursor_coordinate.row == 0
        table.move_cursor(row=1)
        _restore_cursor(table, None)  # None leaves the cursor alone
        assert table.cursor_coordinate.row == 1
        table.clear()
        _restore_cursor(table, Coordinate(5, 0))  # empty table: no raise
        assert table.row_count == 0


async def test_interval_poll_reloads_browser(tmp_path):
    root = _copy_root(tmp_path)
    app = build_app(["--root", str(root), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert len(_projects(app)) == 2
        shutil.copytree(root / "alpha", root / "delta")
        await pilot.pause(0.4)
        assert sorted(r[0] for r in _projects(app)) == ["alpha", "beta", "delta"]


@pytest.mark.parametrize("interval, expected", [("0", 0), ("1.5", 1)])
async def test_interval_timer_only_when_positive(monkeypatch, interval, expected):
    calls = []
    original = SelectionScreen.set_interval

    def spy(self, *args, **kwargs):
        if args and args[0] == float(interval):  # Textual itself also schedules timers
            calls.append(args[0])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(SelectionScreen, "set_interval", spy)
    app = build_app(["--root", str(SAMPLE_ROOT), "--refresh-interval", interval])
    async with app.run_test() as pilot:
        await pilot.pause()
    assert len(calls) == expected


async def test_browser_leaves_files_unchanged(tmp_path):
    root = _copy_root(tmp_path)
    before = _snapshot(root)
    app = _browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r", "enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
    assert _snapshot(root) == before


def test_parse_arguments_browser_options():
    args = parse_arguments([])
    assert args.root == "."
    assert args.refresh_interval == 2.0
    args = parse_arguments(["--root", "/r", "--refresh-interval", "0"])
    assert args.root == "/r"
    assert args.refresh_interval == 0.0 and isinstance(args.refresh_interval, float)


def test_build_app_modes():
    browser = build_app(["--root", "/r", "--refresh-interval", "5"])
    assert browser.project_dir is None
    assert browser.root == Path("/r") and isinstance(browser.root, Path)
    assert browser.refresh_interval == 5.0
    project = build_app(["--project", "/p", "--refresh-interval", "0"])
    assert project.project_dir == Path("/p")
    assert project.refresh_interval == 0.0


def test_selection_and_rollup_constructors():
    screen = SelectionScreen(Path("/r"), refresh_interval=0.5)
    assert screen.root == Path("/r") and screen.refresh_interval == 0.5
    assert SelectionScreen.BINDINGS == [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]
    assert RollupScreen(Path("/p")).refresh_interval == 2.0
    assert ("escape", "back", "Back") in RollupScreen.BINDINGS


# --- feed screen -----------------------------------------------------------

def _tool_rec(second, name="Read", **extra):
    return {"type": "tool_use", "tool_name": name, "timestamp": _ts(second), **extra}


def _write_cli(project: Path, records, mode="w") -> Path:
    path = project / ".claude" / "claude_code_events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in records))
    return path


async def _open_feed(app, pilot) -> DataTable:
    await pilot.pause()
    await pilot.press("f")
    await pilot.pause()
    assert isinstance(app.screen, FeedScreen)
    return app.screen.query_one("#feed", DataTable)


def _feed_rows(table: DataTable) -> list[tuple]:
    return [tuple(table.get_row_at(i)) for i in range(table.row_count)]


def _long_project(tmp_path: Path, count=60) -> Path:
    _write_lifecycle(tmp_path, [_start(1, 0)])
    _write_cli(tmp_path, [_tool_rec(1 + i % 50, f"T{i}") for i in range(count)])
    return tmp_path


def _append_tools(project: Path, count=10, base=100):
    path = project / ".claude" / "claude_code_events.jsonl"
    with open(path, "a", encoding="utf-8") as fh:
        for i in range(count):
            fh.write(json.dumps({"type": "tool_use", "tool_name": f"N{i}",
                                 "timestamp": f"2026-08-29T10:01:{base + i - 100:02d}Z"}) + "\n")


async def test_feed_shows_one_row_per_event():
    app = DeltaTuiApp(FIXTURE_RUN)
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        assert table.row_count == 12
        assert [str(c.label) for c in table.columns.values()] == ["Time", "M#", "Event"]
        rows = _feed_rows(table)
        assert rows[0] == ("10:00:00", "M1", "▶ START")
        assert ("10:00:12", "M1", "✗ Edit") in rows
        assert ("10:00:10", "M1", "· Edit") in rows
        assert ("10:00:20", "M1", "↓ prompt [Phase 1]") in rows
        assert ("10:00:42", "M1", "◼ END (complete)") in rows
        assert table.cursor_type == "none"


async def test_feed_event_text_for_stop_and_unattributed(tmp_path):
    _write_lifecycle(tmp_path, [_start(1, 10)])
    _write_cli(tmp_path, [_tool_rec(1), {"type": "stop", "timestamp": _ts(12)}])
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        assert _feed_rows(table) == [
            ("10:00:01", "-", "· Read"),
            ("10:00:10", "M1", "▶ START"),
            ("10:00:12", "M1", "stop"),
        ]


async def test_feed_refresh_without_new_events_appends_nothing(tmp_path):
    shutil.copytree(FIXTURE_RUN, tmp_path / "p")
    app = DeltaTuiApp(tmp_path / "p")
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        before = _feed_rows(table)
        await pilot.press("r")
        await pilot.pause()
        assert _feed_rows(table) == before
        _append_tools(tmp_path / "p", count=2)
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == len(before) + 2  # the same screen does append new events


async def test_f_pushes_feed_and_escape_pops_back():
    app = DeltaTuiApp(FIXTURE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
        assert app.screen.project_dir == FIXTURE_RUN
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)


async def test_f_passes_thread_and_interval(tmp_path):
    _write_lifecycle(tmp_path, [_start(1, 0)], name="chosen.jsonl")
    app = DeltaTuiApp(tmp_path, thread="chosen", refresh_interval=0)
    async with app.run_test() as pilot:
        await _open_feed(app, pilot)
        assert app.screen.thread == "chosen"
        assert app.screen.refresh_interval == 0


async def test_q_reaches_action_quit_on_feed_screen(monkeypatch):
    app = DeltaTuiApp(FIXTURE_RUN)
    calls = []

    async def spy():
        calls.append(True)

    async with app.run_test() as pilot:
        await _open_feed(app, pilot)
        monkeypatch.setattr(app, "action_quit", spy)
        await pilot.press("q")
        await pilot.pause()
    assert calls == [True]


def test_feed_screen_declarations():
    assert FeedScreen.BINDINGS == [
        ("r", "refresh", "Refresh"),
        ("q", "app.quit", "Quit"),
        ("escape", "app.pop_screen", "Back"),
    ]
    assert ("f", "feed", "Feed") in RollupScreen.BINDINGS
    screen = FeedScreen(Path("/p"))
    assert (screen.project_dir, screen.thread, screen.refresh_interval) == (Path("/p"), None, 2.0)
    assert (screen._seen, screen._last_load_failed) == (0, False)


async def test_feed_follows_bottom_on_mount_and_refresh(tmp_path):
    project = _long_project(tmp_path)
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test(size=(80, 20)) as pilot:
        table = await _open_feed(app, pilot)
        await pilot.pause()
        assert table.max_scroll_y > 0
        assert table.scroll_y == table.max_scroll_y
        before_max = table.max_scroll_y
        _append_tools(project)
        await pilot.press("r")
        await pilot.pause()
        assert table.max_scroll_y > before_max
        assert table.scroll_y == table.max_scroll_y


async def test_feed_scrolled_up_stays_put_until_ctrl_end(tmp_path):
    project = _long_project(tmp_path)
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test(size=(80, 20)) as pilot:
        table = await _open_feed(app, pilot)
        await pilot.pause()
        table.focus()
        await pilot.press("up")
        await pilot.pause()
        assert table.scroll_y < table.max_scroll_y
        held = table.scroll_y
        _append_tools(project)
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y == held
        assert table.scroll_y < table.max_scroll_y
        await pilot.press("ctrl+end")
        await pilot.pause()
        _append_tools(project, count=5, base=120)
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y


async def test_feed_never_clears_table(tmp_path, monkeypatch):
    project = _long_project(tmp_path, count=5)
    app = DeltaTuiApp(project, refresh_interval=0)
    calls = []
    original = DataTable.clear

    def spy(self, *args, **kwargs):
        if self.id == "feed":
            calls.append(True)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(DataTable, "clear", spy)
    async with app.run_test() as pilot:
        await _open_feed(app, pilot)
        _append_tools(project, count=2)
        await pilot.press("r")
        await pilot.pause()
    assert calls == []


async def test_feed_error_row_is_single_across_refreshes(tmp_path):
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        assert _feed_rows(table) == [("-", "-", f".claude directory not found: {tmp_path / '.claude'}")]
        await pilot.press("r", "r")
        await pilot.pause()
        assert table.row_count == 1


async def test_feed_recovers_when_stream_appears(tmp_path):
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        assert table.row_count == 1
        _write_lifecycle(tmp_path, [_start(1, 0), _end(1, 5)])
        _write_cli(tmp_path, [_tool_rec(2)])
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 + 3
        assert _feed_rows(table)[0][0] == "-"


async def test_feed_fail_succeed_fail_twice_adds_one_more_error_row(tmp_path):
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        lifecycle = _write_lifecycle(tmp_path, [_start(1, 0), _end(1, 5)])
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 + 2
        lifecycle.unlink()
        await pilot.press("r", "r")
        await pilot.pause()
        assert table.row_count == 1 + 2 + 1


async def test_feed_unreadable_lifecycle_degrades(tmp_path):
    (tmp_path / ".claude" / "thread.jsonl").mkdir(parents=True)
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        rows = _feed_rows(table)
        assert len(rows) == 1
        assert rows[0][:2] == ("-", "-")
        assert str(tmp_path / ".claude" / "thread.jsonl") in rows[0][2]
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_feed_error_row_is_followed(tmp_path):
    project = _long_project(tmp_path)
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test(size=(80, 20)) as pilot:
        table = await _open_feed(app, pilot)
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y > 0
        (project / ".claude" / "thread.jsonl").unlink()
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 62  # 60 tools + START + the error row
        assert table.scroll_y == table.max_scroll_y


# --- auto-refresh wiring ----------------------------------------------------

@pytest.mark.parametrize("interval, expected", [("0", 0), ("0.75", 1)])
@pytest.mark.parametrize("screen_cls", [RollupScreen, FeedScreen])
async def test_rollup_and_feed_schedule_interval_only_when_positive(
    monkeypatch, screen_cls, interval, expected
):
    calls = []
    original = screen_cls.set_interval

    def spy(self, *args, **kwargs):
        if args and args[0] == float(interval) and args[1] == self._load:
            calls.append(args[0])
        return original(self, *args, **kwargs)

    monkeypatch.setattr(screen_cls, "set_interval", spy)
    app = build_app(["--project", str(FIXTURE_RUN), "--refresh-interval", interval])
    async with app.run_test() as pilot:
        await pilot.pause()
        if screen_cls is FeedScreen:
            await pilot.press("f")
            await pilot.pause()
            assert isinstance(app.screen, FeedScreen)
        await pilot.press("r")  # manual refresh keeps working either way
        await pilot.pause()
    assert len(calls) == expected


async def test_interval_poll_reloads_rollup(tmp_path):
    lifecycle = _write_lifecycle(tmp_path, [_start(1, 0)])
    app = build_app(["--project", str(tmp_path), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert _rows(app)[0][1] == "(open)"
        with open(lifecycle, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_end(1, 7, duration=7.0)) + "\n")
        await pilot.pause(0.4)
        assert _rows(app)[0][1] == "complete"


async def test_interval_poll_appends_to_feed(tmp_path):
    _write_lifecycle(tmp_path, [_start(1, 0)])
    app = build_app(["--project", str(tmp_path), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        table = await _open_feed(app, pilot)
        assert table.row_count == 1
        _write_cli(tmp_path, [_tool_rec(3)])
        await pilot.pause(0.4)
        assert table.row_count == 2


async def test_polling_all_screens_leaves_files_unchanged(tmp_path):
    root = _copy_root(tmp_path)
    before = _snapshot(root)
    app = build_app(["--root", str(root), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert isinstance(app.screen, RollupScreen)
        await pilot.press("f")
        await pilot.pause(0.3)
        assert isinstance(app.screen, FeedScreen)
        await pilot.press("r", "escape", "escape")
        await pilot.pause()
    assert _snapshot(root) == before


async def test_cursor_affordances_across_screens():
    app = _browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.screen.query_one("#projects", DataTable).cursor_type == "row"
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("#rollup", DataTable).cursor_type == "none"
        await pilot.press("f")
        await pilot.pause()
        assert app.screen.query_one("#feed", DataTable).cursor_type == "none"
