import inspect
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from textual.app import App
from textual.widgets import DataTable

from delta_tui import app as app_module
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

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"
T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def ts(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def start(index, s):
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": ts(s)}


def end(index, s, status="complete", dur=12.34):
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "status": status,
        "duration_seconds": dur,
        "timestamp": ts(s),
    }


def write_stream(project: Path, records: list[dict], mode="w") -> Path:
    claude = project / ".claude"
    claude.mkdir(exist_ok=True)
    path = claude / "thread.jsonl"
    with open(path, mode, encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")
    return path


def snapshot(root: Path):
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def rows(table: DataTable) -> list[list[str]]:
    return [list(table.get_row_at(i)) for i in range(table.row_count)]


async def mounted_table(pilot) -> DataTable:
    await pilot.pause()
    return pilot.app.screen.query_one("#rollup", DataTable)


# ---- mount ------------------------------------------------------------


async def test_mount_row_count_matches_fixture_windows():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert isinstance(app.screen, RollupScreen)
        assert table.row_count == 3
        assert [c.label.plain for c in table.columns.values()] == [
            "M#",
            "Status",
            "Duration",
            "Tools",
            "Errors",
            "Phases",
        ]
        assert table.cursor_type == "none"
        first = rows(table)[0]
        assert first[:3] == ["1", "complete", "42.5s"]


async def test_screen_is_pushed_once():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await mounted_table(pilot)
        assert sum(isinstance(s, RollupScreen) for s in app.screen_stack) == 1


async def test_fixture_untouched_by_running_app():
    before = snapshot(FIXTURE)
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await mounted_table(pilot)
        await pilot.press("r")
        await pilot.pause()
    assert snapshot(FIXTURE) == before


# ---- refresh ----------------------------------------------------------


async def test_refresh_is_idempotent_on_fixture():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        before = rows(table)
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 3
        assert rows(table) == before


async def test_refresh_picks_up_appended_end(tmp_path):
    write_stream(tmp_path, [start(1, 0)])
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert rows(table) == [["1", "(open)", "-", "0", "0", "0"]]

        write_stream(tmp_path, [end(1, 5)], mode="a")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1
        assert rows(table)[0][:3] == ["1", "complete", "12.3s"]


# ---- quit -------------------------------------------------------------


async def test_q_invokes_app_action_quit(monkeypatch):
    calls = []

    async def spy(self):
        calls.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await mounted_table(pilot)
        assert calls == []
        await pilot.press("q")
        await pilot.pause()
        assert calls == [app]


def test_bindings_are_prescribed():
    assert ("r", "refresh", "Refresh") in RollupScreen.BINDINGS
    assert ("q", "app.quit", "Quit") in RollupScreen.BINDINGS


# ---- degradation ------------------------------------------------------


async def test_missing_claude_dir_degrades_to_one_row(tmp_path):
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert table.row_count == 1
        cells = rows(table)[0]
        assert cells[0] == "-"
        assert ".claude directory not found" in cells[1]
        assert cells[2:] == ["-", "-", "-", "-"]
        # refresh on a degraded view stays degraded and does not raise
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_oserror_other_than_missing_degrades(tmp_path, monkeypatch):
    def boom(project_dir, thread=None):
        raise PermissionError("distinctive-denied-xyzzy")

    monkeypatch.setattr(app_module, "load_rollup", boom)
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert rows(table) == [["-", "distinctive-denied-xyzzy", "-", "-", "-", "-"]]


async def test_recovers_after_degradation(tmp_path):
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert ".claude directory not found" in rows(table)[0][1]
        write_stream(tmp_path, [start(1, 0), end(1, 3)])
        await pilot.press("r")
        await pilot.pause()
        assert rows(table)[0][:3] == ["1", "complete", "12.3s"]


# ---- window rendering -------------------------------------------------


async def test_interrupted_window_rendering(tmp_path):
    write_stream(tmp_path, [start(1, 0), start(2, 10), end(2, 20)])
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert table.row_count == 2
        first = rows(table)[0]
        assert first[0] == "1"
        assert first[1] == "interrupted"
        assert first[2] == "-"
        assert rows(table)[1][:3] == ["2", "complete", "12.3s"]


async def test_open_window_rendering_on_fixture():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        third = rows(table)[2]
        assert third[0] == "3"
        assert third[1] == "(open)"
        assert third[2] == "-"


async def test_thread_option_selects_lifecycle():
    app = DeltaTuiApp(project_dir=FIXTURE, thread="sample-thread")
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert table.row_count == 3


async def test_unknown_thread_degrades():
    app = DeltaTuiApp(project_dir=FIXTURE, thread="no-such-thread")
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert table.row_count == 1
        assert "Lifecycle file not found" in rows(table)[0][1]


# ---- CLI --------------------------------------------------------------


def test_parse_arguments_defaults():
    args = parse_arguments([])
    assert args.project is None
    assert args.root == "."
    assert args.refresh_interval == 2.0
    assert args.thread is None


def test_parse_arguments_values():
    args = parse_arguments(["--project", "/x/y", "--thread", "t1"])
    assert args.project == "/x/y"
    assert args.thread == "t1"


def test_build_app():
    built = build_app(["--project", "/x/y", "--thread", "t1"])
    assert isinstance(built, DeltaTuiApp)
    assert built.project_dir == Path("/x/y")
    assert built.thread == "t1"


def test_main_is_sync_and_returns_zero(monkeypatch):
    assert not inspect.iscoroutinefunction(main)
    ran = []
    monkeypatch.setattr(DeltaTuiApp, "run", lambda self, *a, **k: ran.append(self))
    assert main(["--project", str(FIXTURE)]) == 0
    assert len(ran) == 1
    assert ran[0].project_dir == FIXTURE


# ---- Milestone 3: project browser ------------------------------------------


async def projects_table(pilot) -> DataTable:
    await pilot.pause()
    return pilot.app.screen.query_one("#projects", DataTable)


def browser_app(root: Path, interval: str = "0") -> DeltaTuiApp:
    return build_app(["--root", str(root), "--refresh-interval", interval])


def copy_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


def make_gamma_unreadable(root: Path) -> None:
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)


def by_name(table: DataTable) -> dict[str, list[str]]:
    return {r[0]: r for r in rows(table)}


async def test_browser_shows_one_row_per_project():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        assert isinstance(app.screen, SelectionScreen)
        assert table.row_count == 2
        assert table.cursor_type == "row"
        assert [c.label.plain for c in table.columns.values()] == [
            "Project",
            "Milestones",
            "Status",
        ]
        assert set(by_name(table)) == {"alpha", "beta"}


async def test_status_cells_complete_open_and_none(tmp_path):
    root = copy_root(tmp_path)
    (root / "empty" / ".claude").mkdir(parents=True)
    app = browser_app(root)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        cells = by_name(table)
        assert cells["alpha"] == ["alpha", "2", "complete"]
        assert cells["beta"] == ["beta", "1", "(open)"]
        assert cells["empty"] == ["empty", "0", "(none)"]


async def test_empty_root_row(tmp_path):
    app = browser_app(tmp_path)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        assert rows(table) == [[f"(no projects under {tmp_path})", "-", "-"]]


async def test_nonexistent_root_row(tmp_path):
    missing = tmp_path / "does-not-exist"
    app = browser_app(missing)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        assert rows(table) == [[f"(cannot list {missing})", "-", "-"]]
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_enter_drills_into_rollup():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        name = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == SAMPLE_ROOT / name
        assert app.screen.query_one("#rollup", DataTable).row_count >= 1


async def test_enter_on_keyless_rows_pushes_nothing(tmp_path):
    for root in (tmp_path, tmp_path / "does-not-exist"):
        app = browser_app(root)
        async with app.run_test() as pilot:
            await projects_table(pilot)
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, SelectionScreen)
            assert len(app.screen_stack) == 2


async def test_escape_returns_with_cursor_restored(tmp_path):
    root = copy_root(tmp_path)
    app = browser_app(root)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        browser = app.screen
        await pilot.press("down")
        assert table.cursor_coordinate.row == 1
        selected = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == root / selected
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is browser
        assert table.cursor_coordinate.row == 1
        key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        assert key == selected


async def test_project_mode_escape_is_disabled():
    app = build_app(["--project", str(FIXTURE)])
    async with app.run_test() as pilot:
        await mounted_table(pilot)
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.check_action("back", ()) is False
        assert app.screen.check_action("refresh", ()) is True
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert len(app.screen_stack) == 2


async def test_back_enabled_when_opened_from_browser():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await projects_table(pilot)
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.check_action("back", ()) is True


async def test_unreadable_lifecycle_project_in_ui(tmp_path):
    root = copy_root(tmp_path)
    make_gamma_unreadable(root)
    app = browser_app(root)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        cells = by_name(table)
        assert set(cells) == {"alpha", "beta", "gamma"}
        assert cells["gamma"] == ["gamma", "0", "(none)"]
        assert cells["alpha"][2] == "complete"
        table.move_cursor(row=table.get_row_index("gamma"))
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        rollup = app.screen.query_one("#rollup", DataTable)
        assert rollup.row_count == 1


async def test_q_on_browser_reaches_app_quit(monkeypatch):
    calls = []

    async def spy(self):
        calls.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await projects_table(pilot)
        await pilot.press("q")
        await pilot.pause()
        assert calls == [app]


def spy_load_timers(monkeypatch) -> list:
    """Record SelectionScreen.set_interval calls that target `_load`.

    The Screen base class schedules its own timers through set_interval, so the
    original is always called and only `_load` registrations are recorded.
    """
    calls = []
    original = SelectionScreen.set_interval

    def wrapper(self, interval, callback=None, *args, **kwargs):
        if callback == self._load:
            calls.append((self, interval))
        return original(self, interval, callback, *args, **kwargs)

    monkeypatch.setattr(SelectionScreen, "set_interval", wrapper)
    return calls


async def test_interval_zero_schedules_no_timer(monkeypatch):
    calls = spy_load_timers(monkeypatch)
    app = browser_app(SAMPLE_ROOT, "0")
    async with app.run_test() as pilot:
        await projects_table(pilot)
    assert calls == []


async def test_positive_interval_registers_load(monkeypatch):
    calls = spy_load_timers(monkeypatch)
    app = browser_app(SAMPLE_ROOT, "7.5")
    async with app.run_test() as pilot:
        await projects_table(pilot)
        screen = app.screen
    assert calls == [(screen, 7.5)]


async def test_cursor_preserved_across_reload_and_clamped(tmp_path):
    root = copy_root(tmp_path)
    app = browser_app(root)
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        table.move_cursor(row=1)
        app.screen._load()
        assert table.cursor_coordinate.row == 1
        # remove one project: the old row 1 no longer exists
        shutil.rmtree(root / "alpha")
        app.screen._load()
        assert table.row_count == 1
        assert table.cursor_coordinate.row == 0
        # remove the rest: the empty-root row, cursor does not crash
        shutil.rmtree(root / "beta")
        await pilot.press("r")
        await pilot.pause()
        assert rows(table) == [[f"(no projects under {root})", "-", "-"]]


def test_restore_cursor_helper():
    class Fake:
        def __init__(self, count):
            self.row_count = count
            self.moved = []

        def move_cursor(self, **kw):
            self.moved.append(kw)

    from textual.coordinate import Coordinate

    table = Fake(3)
    _restore_cursor(table, None)
    assert table.moved == []
    _restore_cursor(Fake(0), Coordinate(2, 0))
    _restore_cursor(table, Coordinate(5, 1))
    assert table.moved == [{"row": 2, "column": 1}]


async def test_browser_leaves_files_untouched(tmp_path):
    root = copy_root(tmp_path)
    before = snapshot(root)
    app = browser_app(root)
    async with app.run_test() as pilot:
        await projects_table(pilot)
        await pilot.press("r")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
    assert snapshot(root) == before


def test_build_app_modes():
    browser = build_app(["--root", "/r", "--refresh-interval", "0.5"])
    assert browser.project_dir is None
    assert browser.root == Path("/r")
    assert browser.refresh_interval == 0.5
    direct = build_app(["--project", "/p"])
    assert direct.project_dir == Path("/p")


def test_prior_exports_remain():
    import delta_tui

    for name in (
        "MilestoneWindow",
        "MilestoneRollup",
        "read_jsonl",
        "resolve_event_sources",
        "milestone_windows",
        "build_rollup",
        "load_rollup",
        "ProjectInfo",
        "list_projects",
    ):
        assert hasattr(delta_tui, name)
        assert name in delta_tui.__all__


# ---- Milestone 4: feed screen and auto-refresh -----------------------------

from delta_tui.data import load_feed  # noqa: E402


def feed_app(project: Path, interval: str = "0", *extra: str) -> DeltaTuiApp:
    return build_app(
        ["--project", str(project), "--refresh-interval", interval, *extra]
    )


async def open_feed(pilot) -> DataTable:
    await pilot.pause()
    await pilot.press("f")
    await pilot.pause()
    assert isinstance(pilot.app.screen, FeedScreen)
    return pilot.app.screen.query_one("#feed", DataTable)


def cli_path(project: Path) -> Path:
    return project / ".claude" / "claude_code_events.jsonl"


def append_tools(project: Path, count: int, first: int, label="Read") -> None:
    with open(cli_path(project), "a", encoding="utf-8") as fh:
        for i in range(count):
            record = {
                "type": "tool_use",
                "tool_name": label,
                "timestamp": ts(first + i),
                "foreman_session": True,
            }
            fh.write(json.dumps(record) + "\n")


def long_project(tmp_path: Path, count: int = 60) -> Path:
    project = tmp_path / "long"
    project.mkdir()
    write_stream(project, [start(1, 0)])
    append_tools(project, count, 1)
    return project


def test_feed_screen_bindings_and_constructor():
    assert ("r", "refresh", "Refresh") in FeedScreen.BINDINGS
    assert ("q", "app.quit", "Quit") in FeedScreen.BINDINGS
    assert ("escape", "app.pop_screen", "Back") in FeedScreen.BINDINGS
    assert ("f", "feed", "Feed") in RollupScreen.BINDINGS
    screen = FeedScreen(FIXTURE)
    assert (screen._seen, screen.thread, screen.refresh_interval) == (0, None, 2.0)


async def test_feed_mounts_one_row_per_event():
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        events = load_feed(FIXTURE)
        assert table.row_count == len(events)
        assert [c.label.plain for c in table.columns.values()] == ["Time", "M#", "Event"]
        assert table.cursor_type == "none"
        got = rows(table)
        assert got[0] == ["10:00:00", "M1", "▶ START"]
        assert got[1] == ["10:00:05", "M1", "· Read"]
        assert ["10:00:12", "M1", "✗ Edit"] in got
        assert ["10:00:20", "M1", "↓ prompt [Phase 1]"] in got
        assert ["10:00:42", "M1", "◼ END (complete)"] in got


async def test_feed_row_labels_stop_and_unattributed(tmp_path):
    write_stream(tmp_path, [start(1, 10)])
    records = [
        {"type": "stop", "timestamp": ts(20)},
        {"type": "tool_use", "tool_name": "Early", "timestamp": ts(1)},
    ]
    cli_path(tmp_path).write_text("".join(json.dumps(r) + "\n" for r in records))
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        assert rows(table) == [
            ["12:00:01", "-", "· Early"],
            ["12:00:10", "M1", "▶ START"],
            ["12:00:20", "M1", "stop"],
        ]


async def test_refresh_without_changes_appends_nothing():
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        count = table.row_count
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == count


async def test_refresh_appends_only_new_events(tmp_path):
    project = long_project(tmp_path, 3)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        assert table.row_count == 4
        append_tools(project, 2, 50, "Grep")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 6
        assert rows(table)[-1][2] == "· Grep"


async def test_f_pushes_feed_and_escape_returns():
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        rollup = app.screen
        assert isinstance(rollup, RollupScreen)
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
        assert app.screen.project_dir == FIXTURE
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is rollup


async def test_feed_receives_thread_and_interval():
    app = feed_app(FIXTURE, "3.5", "--thread", "sample-thread")
    async with app.run_test() as pilot:
        await open_feed(pilot)
        assert app.screen.thread == "sample-thread"
        assert app.screen.refresh_interval == 3.5


async def test_q_on_feed_dispatches_to_app_quit(monkeypatch):
    calls = []

    async def spy(self):
        calls.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        await pilot.press("q")
        await pilot.pause()
        assert calls == [app]


# ---- scroll following ------------------------------------------------------


async def test_feed_follows_bottom_on_mount_and_refresh(tmp_path):
    project = long_project(tmp_path)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        await pilot.pause()
        assert table.max_scroll_y > 0
        assert table.scroll_y == table.max_scroll_y
        old_max = table.max_scroll_y
        append_tools(project, 30, 100)
        await pilot.press("r")
        await pilot.pause()
        assert table.max_scroll_y > old_max
        assert table.scroll_y == table.max_scroll_y


async def test_feed_scrolled_up_is_left_alone(tmp_path):
    project = long_project(tmp_path)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        await pilot.pause()
        app.screen.set_focus(table)
        await pilot.press("up")
        await pilot.pause()
        assert table.scroll_y < table.max_scroll_y
        before = table.scroll_y
        append_tools(project, 30, 100)
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y == before
        assert table.scroll_y < table.max_scroll_y


async def test_feed_resumes_following_after_ctrl_end(tmp_path):
    project = long_project(tmp_path)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        await pilot.pause()
        app.screen.set_focus(table)
        await pilot.press("up")
        await pilot.pause()
        append_tools(project, 30, 100)
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y < table.max_scroll_y
        await pilot.press("ctrl+end")
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y
        append_tools(project, 30, 200)
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y


# ---- feed failure runs -----------------------------------------------------


def missing_claude_message(tmp_path: Path) -> str:
    return str(FileNotFoundError(f".claude directory not found: {tmp_path / '.claude'}"))


async def test_missing_stream_one_row_deduplicated(tmp_path):
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        expected = ["-", "-", missing_claude_message(tmp_path)]
        assert rows(table) == [expected]
        await pilot.press("r")
        await pilot.press("r")
        await pilot.pause()
        assert rows(table) == [expected]


async def test_stream_appearing_after_failure_keeps_error_row(tmp_path):
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        shutil.copytree(FIXTURE / ".claude", tmp_path / ".claude")
        await pilot.press("r")
        await pilot.pause()
        events = load_feed(tmp_path)
        assert table.row_count == 1 + len(events)
        assert rows(table)[0][:2] == ["-", "-"]
        assert rows(table)[1][2] == "▶ START"


async def test_fail_succeed_fail_fail(tmp_path):
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        shutil.copytree(FIXTURE / ".claude", tmp_path / ".claude")
        await pilot.press("r")
        await pilot.pause()
        n_events = len(load_feed(tmp_path))
        assert table.row_count == 1 + n_events
        shutil.rmtree(tmp_path / ".claude")
        await pilot.press("r")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 2 + n_events
        assert rows(table)[-1][:2] == ["-", "-"]


async def test_unreadable_lifecycle_stream_one_row(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "thread.jsonl").mkdir()
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        assert table.row_count == 1
        assert rows(table)[0][:2] == ["-", "-"]
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_feed_shrinking_stream_does_not_crash(tmp_path):
    project = long_project(tmp_path, 3)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        cli_path(project).write_text("")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 4  # append-only: nothing removed


# ---- auto-refresh ----------------------------------------------------------


def spy_all_timers(monkeypatch) -> list:
    """Record (screen class name, interval) for set_interval calls targeting _load."""
    calls = []
    for cls in (SelectionScreen, RollupScreen, FeedScreen):
        original = cls.set_interval

        def wrapper(self, interval, callback=None, *args, __orig=original, **kwargs):
            if callback == self._load:
                calls.append((type(self).__name__, interval))
            return __orig(self, interval, callback, *args, **kwargs)

        monkeypatch.setattr(cls, "set_interval", wrapper)
    return calls


async def test_interval_zero_schedules_no_timer_on_any_screen(monkeypatch):
    calls = spy_all_timers(monkeypatch)
    app = browser_app(SAMPLE_ROOT, "0")
    async with app.run_test() as pilot:
        await projects_table(pilot)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
        table = app.screen.query_one("#feed", DataTable)
        count = table.row_count
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == count
    assert calls == []


async def test_positive_interval_one_timer_per_screen(monkeypatch):
    calls = spy_all_timers(monkeypatch)
    app = browser_app(SAMPLE_ROOT, "9")
    async with app.run_test() as pilot:
        await projects_table(pilot)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
    assert calls == [
        ("SelectionScreen", 9.0),
        ("RollupScreen", 9.0),
        ("FeedScreen", 9.0),
    ]


async def test_interval_tick_appends_new_events_and_is_read_only(tmp_path):
    project = tmp_path / "proj"
    shutil.copytree(FIXTURE, project)
    app = feed_app(project, "0.05")
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        count = table.row_count
        with open(cli_path(project), "a", encoding="utf-8") as fh:
            for minute in (10, 11):
                fh.write(
                    json.dumps(
                        {
                            "type": "tool_use",
                            "tool_name": "Tick",
                            "timestamp": f"2026-08-29T11:{minute}:00Z",
                        }
                    )
                    + "\n"
                )
        after_append = snapshot(project)
        await pilot.pause(0.4)
        assert table.row_count == count + 2
        assert rows(table)[-1][2] == "· Tick"
        assert snapshot(project) == after_append


async def test_interval_tick_refreshes_rollup(tmp_path):
    write_stream(tmp_path, [start(1, 0)])
    app = feed_app(tmp_path, "0.05")
    async with app.run_test() as pilot:
        table = await mounted_table(pilot)
        assert rows(table)[0][1] == "(open)"
        write_stream(tmp_path, [end(1, 5)], mode="a")
        await pilot.pause(0.4)
        assert rows(table)[0][1] == "complete"


async def test_feed_leaves_fixture_untouched():
    before = snapshot(FIXTURE)
    app = feed_app(FIXTURE, "0.05")
    async with app.run_test() as pilot:
        await open_feed(pilot)
        await pilot.press("r")
        await pilot.pause(0.2)
        await pilot.press("escape")
        await pilot.pause()
    assert snapshot(FIXTURE) == before


# ---- cursor affordance -----------------------------------------------------


async def test_cursor_types_across_screens():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        projects = await projects_table(pilot)
        assert projects.cursor_type == "row"
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("#rollup", DataTable).cursor_type == "none"
        await pilot.press("f")
        await pilot.pause()
        assert app.screen.query_one("#feed", DataTable).cursor_type == "none"


async def test_selection_cursor_survives_timer_ticks(tmp_path):
    root = copy_root(tmp_path)
    app = browser_app(root, "0.05")
    async with app.run_test() as pilot:
        table = await projects_table(pilot)
        table.move_cursor(row=1)
        await pilot.pause(0.3)
        assert table.cursor_coordinate.row == 1
        shutil.rmtree(root / "beta")
        shutil.rmtree(root / "alpha")
        await pilot.pause(0.3)
        assert table.row_count == 1
        assert table.cursor_coordinate.row == 0


def test_feed_screen_not_exported_from_package():
    import delta_tui

    assert "FeedScreen" not in delta_tui.__all__
    for name in ("FollowEvent", "attribute_milestone", "build_feed", "load_feed"):
        assert name in delta_tui.__all__
