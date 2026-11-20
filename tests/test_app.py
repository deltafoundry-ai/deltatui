"""Headless tests for the rollup app (delta_tui/app.py)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from textual.coordinate import Coordinate
from textual.widgets import DataTable

from delta_tui.app import (
    DeltaTuiApp,
    FeedScreen,
    RollupScreen,
    SelectionScreen,
    _restore_cursor,
    build_app,
    parse_arguments,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
PHASE1 = "Do it.\n\nThis invocation is Phase 1 (Implement) of the protocol."


def start(index: int, stamp: str) -> dict:
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": stamp}


def end(index: int, stamp: str, duration: float) -> dict:
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "status": "complete",
        "duration_seconds": duration,
        "timestamp": stamp,
    }


def stamp(seconds: float) -> str:
    whole = int(seconds)
    frac = seconds - whole
    base = f"2026-01-01T10:{whole // 60:02d}:{whole % 60:02d}"
    return base + (f"{frac:.1f}"[1:] if frac else "") + "Z"


def write_jsonl(path: Path, records: list[dict], mode: str = "w") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def make_project(tmp_path: Path, lifecycle: list[dict], events: list[dict] | None = None) -> Path:
    claude = tmp_path / ".claude"
    write_jsonl(claude / "thread.jsonl", lifecycle)
    if events is not None:
        write_jsonl(claude / "claude_code_events.jsonl", events)
    return tmp_path


def table_of(app: DeltaTuiApp) -> DataTable:
    return app.screen.query_one("#rollup", DataTable)


def rows_of(table: DataTable) -> list[tuple]:
    return [tuple(table.get_row_at(i)) for i in range(table.row_count)]


def fixture_digest() -> dict[str, str]:
    return {
        str(p.relative_to(FIXTURE)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(FIXTURE.rglob("*"))
        if p.is_file()
    }


async def test_mount_row_count_and_columns():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        table = table_of(app)
        assert table.row_count == 3
        assert table.cursor_type == "none"
        labels = [str(col.label) for col in table.columns.values()]
        assert labels == ["M#", "Status", "Duration", "Tools", "Errors",
                          "P1", "P2", "Test", "Other", "Model"]
        rows = rows_of(table)
        assert rows[0][:3] == ("1", "complete", "42.5s")
        assert rows[1][:3] == ("2", "complete", "63.0s")
        assert rows[2][:3] == ("3", "(open)", "-")


async def test_refresh_is_idempotent():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        before = rows_of(table_of(app))
        await pilot.press("r")
        await pilot.pause()
        assert table_of(app).row_count == 3
        assert rows_of(table_of(app)) == before


async def test_appended_end_shows_after_refresh(tmp_path):
    project = make_project(tmp_path, [start(1, stamp(0))], [])
    app = DeltaTuiApp(project_dir=project)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        assert rows_of(table)[0][:3] == ("1", "(open)", "-")
        write_jsonl(project / ".claude" / "thread.jsonl", [end(1, stamp(30), 29.5)], mode="a")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1
        assert rows_of(table)[0][:3] == ("1", "complete", "29.5s")


async def test_quit_binding_calls_action_quit(monkeypatch):
    calls: list[bool] = []

    async def spy(self):
        calls.append(True)

    monkeypatch.setattr(DeltaTuiApp, "action_quit", spy)
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert calls == [True]


async def test_missing_claude_degrades_and_recovers(tmp_path):
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        message = str(FileNotFoundError(f".claude directory not found: {tmp_path / '.claude'}"))
        assert tuple(table.get_row_at(0)) == (
            "-", message, "-", "-", "-", "-", "-", "-", "-", "-",
        )
        shutil.copytree(FIXTURE / ".claude", tmp_path / ".claude")
        await pilot.press("r")
        await pilot.pause()
        rows = rows_of(table)
        assert len(rows) == 3
        assert all(row[0] != "-" for row in rows)
        assert [row[0] for row in rows] == ["1", "2", "3"]


async def test_unreadable_stream_degrades(tmp_path, monkeypatch):
    import delta_tui.app as app_module

    def boom(project_dir, thread=None):
        raise PermissionError("denied-distinctive-xyz")

    monkeypatch.setattr(app_module, "load_rollup", boom)
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        assert tuple(table.get_row_at(0)) == (
            "-", "denied-distinctive-xyz", "-", "-", "-", "-", "-", "-", "-", "-",
        )
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_interrupted_window_rendering(tmp_path):
    lifecycle = [start(1, stamp(0)), start(2, stamp(10)), end(2, stamp(20), 10.0)]
    project = make_project(tmp_path, lifecycle, [])
    app = DeltaTuiApp(project_dir=project)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = rows_of(table_of(app))
        assert len(rows) == 2
        assert rows[0][:3] == ("1", "interrupted", "-")
        assert rows[1][:3] == ("2", "complete", "10.0s")


async def test_phase_split_formatting(tmp_path):
    session = "s"
    events = [
        {"type": "user_prompt_submit", "timestamp": stamp(0), "session_id": session,
         "prompt": PHASE1},
        {"type": "tool_use", "tool_name": "Bash", "timestamp": stamp(10),
         "session_id": session, "tool_use_id": "t1",
         "tool_input": {"command": "pytest tests"}},
        {"type": "tool_result", "timestamp": stamp(40.6), "session_id": session,
         "tool_use_id": "t1"},
        {"type": "stop", "timestamp": stamp(100), "session_id": session},
    ]
    project = make_project(tmp_path, [start(1, stamp(0))], events)
    app = DeltaTuiApp(project_dir=project)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = rows_of(table_of(app))
        assert len(rows) == 1
        assert rows[0][1] == "(open)"
        assert rows[0][5:] == ("100s", "-", "31s", "0s", "69s")


async def test_run_leaves_fixture_unchanged():
    before = fixture_digest()
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
    assert fixture_digest() == before


def test_parse_arguments_defaults_and_explicit():
    args = parse_arguments([])
    assert args.project is None
    assert args.root == "."
    assert args.refresh_interval == 2.0
    assert args.thread is None
    args = parse_arguments(["--project", "/some/dir", "--thread", "abc"])
    assert args.project == "/some/dir"
    assert args.thread == "abc"


def test_build_app_returns_initialized_app():
    app = build_app(["--project", "/some/dir", "--thread", "abc"])
    assert isinstance(app, DeltaTuiApp)
    assert app.project_dir == Path("/some/dir")
    assert app.thread == "abc"
    default = build_app([])
    assert default.project_dir is None
    assert default.root == Path(".")
    assert default.thread is None


def test_main_is_sync_and_returns_zero(monkeypatch):
    import inspect

    import delta_tui.app as app_module

    ran: list[DeltaTuiApp] = []
    monkeypatch.setattr(DeltaTuiApp, "run", lambda self, *a, **k: ran.append(self))
    assert not inspect.iscoroutinefunction(app_module.main)
    assert app_module.main(["--project", "/x"]) == 0
    assert len(ran) == 1 and ran[0].project_dir == Path("/x")


# --------------------------------------------------------------------------
# Project browser (M3)
# --------------------------------------------------------------------------

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


def browser_table(app: DeltaTuiApp) -> DataTable:
    return app.screen.query_one("#projects", DataTable)


def root_digest() -> dict[str, tuple[str, int]]:
    return {
        str(p.relative_to(SAMPLE_ROOT)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        for p in sorted(SAMPLE_ROOT.rglob("*"))
        if p.is_file()
    }


def browser_app(root: Path) -> DeltaTuiApp:
    return build_app(["--root", str(root), "--refresh-interval", "0"])


def test_default_refresh_intervals():
    assert SelectionScreen(Path(".")).refresh_interval == 2.0
    assert RollupScreen(Path(".")).refresh_interval == 2.0
    assert SelectionScreen(Path("."), refresh_interval=0).refresh_interval == 0


def test_parse_arguments_browser_options():
    args = parse_arguments(["--root", "/r", "--refresh-interval", "0"])
    assert args.root == "/r"
    assert args.refresh_interval == 0.0
    assert args.project is None


def test_build_app_passes_refresh_interval_in_both_modes():
    assert build_app(["--refresh-interval", "0"]).refresh_interval == 0.0
    assert build_app(["--project", "/p", "--refresh-interval", "3"]).refresh_interval == 3.0
    assert build_app(["--root", "/r"]).root == Path("/r")


async def test_browser_lists_one_row_per_project():
    before = root_digest()
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        table = browser_table(app)
        assert table.cursor_type == "row"
        labels = [str(col.label) for col in table.columns.values()]
        assert labels == ["Project", "Milestones", "Status"]
        rows = {row[0]: row for row in rows_of(table)}
        assert set(rows) == {"alpha", "beta"}
        assert table.row_count == 2
        assert rows["alpha"] == ("alpha", "2", "complete")
        assert rows["beta"] == ("beta", "1", "(open)")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 2
    assert root_digest() == before


async def test_empty_root_row(tmp_path):
    app = browser_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = browser_table(app)
        assert table.row_count == 1
        assert tuple(table.get_row_at(0)) == (f"(no projects under {tmp_path})", "-", "-")


async def test_missing_root_row(tmp_path):
    root = tmp_path / "does-not-exist"
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = browser_table(app)
        assert table.row_count == 1
        assert tuple(table.get_row_at(0)) == (f"(cannot list {root})", "-", "-")


async def test_enter_on_empty_root_row_pushes_nothing(tmp_path):
    app = browser_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen
        assert isinstance(app.screen, SelectionScreen)


async def test_enter_on_missing_root_row_pushes_nothing(tmp_path):
    app = browser_app(tmp_path / "nope")
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)


async def test_enter_drills_into_rollup_and_escape_preserves_cursor():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        browser = app.screen
        table = browser_table(app)
        await pilot.press("down")
        await pilot.pause()
        assert table.cursor_coordinate.row == 1
        selected = table.get_row_at(1)[0]
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == SAMPLE_ROOT / selected
        assert app.screen.refresh_interval == 0.0
        assert app.screen.check_action("back", ()) is True
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is browser
        assert browser_table(app).cursor_coordinate.row == 1
        assert browser_table(app).get_row_at(1)[0] == selected


async def test_enter_on_first_row_pushes_rollup():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)


async def test_escape_does_nothing_in_project_mode():
    app = build_app(["--project", str(FIXTURE), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, RollupScreen)
        assert screen.check_action("back", ()) is False
        assert screen.check_action("refresh", ()) is True
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        assert table_of(app).row_count == 3


async def test_status_cells_and_unreadable_project(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    (root / "empty" / ".claude").mkdir(parents=True)
    (root / "broken" / ".claude" / "broken-thread.jsonl").mkdir(parents=True)
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = {row[0]: row for row in rows_of(browser_table(app))}
        assert set(rows) == {"alpha", "beta", "empty", "broken"}
        assert rows["empty"] == ("empty", "0", "(none)")
        assert rows["broken"] == ("broken", "0", "(none)")
        assert rows["alpha"][2] == "complete"
        assert rows["beta"][2] == "(open)"
        # Drill into the unreadable project: one explanatory row, no crash.
        table = browser_table(app)
        keys = [row[0] for row in rows_of(table)]
        for _ in range(keys.index("broken")):
            await pilot.press("down")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        rollup = table_of(app)
        assert rollup.row_count == 1
        assert rows_of(rollup)[0][0] == "-"
        assert rows_of(rollup)[0][1] != "-"


async def test_refresh_preserves_cursor_on_row(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")
        await pilot.press("r")
        await pilot.pause()
        assert browser_table(app).cursor_coordinate.row == 1
        shutil.rmtree(root / "beta")
        shutil.rmtree(root / "alpha")
        await pilot.press("r")
        await pilot.pause()
        # Cleared root: empty-root row, cursor clamped into the single row.
        assert browser_table(app).row_count == 1
        assert browser_table(app).cursor_coordinate.row == 0


async def test_interval_poll_picks_up_new_project(tmp_path):
    app = build_app(["--root", str(tmp_path), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert browser_table(app).row_count == 1
        shutil.copytree(SAMPLE_ROOT / "alpha", tmp_path / "alpha")
        await pilot.pause(0.3)
        rows = rows_of(browser_table(app))
        assert [row[0] for row in rows] == ["alpha"]


async def test_no_interval_timer_when_zero(tmp_path):
    calls: list[bool] = []
    app = browser_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        original = screen._load
        screen._load = lambda: calls.append(True) or original()
        await pilot.pause(0.3)
        assert calls == []


async def test_browser_quit_binding(monkeypatch):
    calls: list[bool] = []

    async def spy(self):
        calls.append(True)

    monkeypatch.setattr(DeltaTuiApp, "action_quit", spy)
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert calls == [True]


def test_restore_cursor_clamps_and_none_leaves():
    class FakeTable:
        def __init__(self, count: int, at: Coordinate):
            self.row_count = count
            self.cursor_coordinate = at

    table = FakeTable(3, Coordinate(0, 0))
    _restore_cursor(table, Coordinate(2, 0))
    assert table.cursor_coordinate == Coordinate(2, 0)
    _restore_cursor(table, Coordinate(9, 0))
    assert table.cursor_coordinate == Coordinate(2, 0)
    table.cursor_coordinate = Coordinate(1, 0)
    _restore_cursor(table, None)
    assert table.cursor_coordinate == Coordinate(1, 0)
    empty = FakeTable(0, Coordinate(0, 0))
    _restore_cursor(empty, Coordinate(5, 0))
    assert empty.cursor_coordinate == Coordinate(0, 0)


# --------------------------------------------------------------------------
# Feed screen + auto-refresh (M4)
# --------------------------------------------------------------------------

LOG = "claude_code_events.jsonl"


def feed_table(app: DeltaTuiApp) -> DataTable:
    return app.screen.query_one("#feed", DataTable)


def feed_app(project: Path, interval: float = 0) -> DeltaTuiApp:
    return build_app(["--project", str(project), "--refresh-interval", str(interval)])


async def open_feed(app: DeltaTuiApp, pilot) -> DataTable:
    await pilot.pause()
    await pilot.press("f")
    await pilot.pause()
    assert isinstance(app.screen, FeedScreen)
    return feed_table(app)


def tool_events(count: int, offset: int = 0) -> list[dict]:
    return [
        {"type": "tool_use", "tool_name": f"T{offset + i}", "timestamp": stamp(offset + i),
         "session_id": "s", "tool_use_id": f"u{offset + i}"}
        for i in range(count)
    ]


async def test_f_pushes_feed_with_row_per_event_and_columns():
    before = fixture_digest()
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert table.cursor_type == "none"
        assert [str(c.label) for c in table.columns.values()] == ["Time", "M#", "Event"]
        from delta_tui.data import load_feed

        events = load_feed(FIXTURE)
        assert table.row_count == len(events) > 0
        rows = rows_of(table)
        assert rows[0] == ("10:00:00", "M1", "▶ START")
        assert ("10:00:12", "M1", "✗ Edit") in rows
        assert ("10:00:05", "M1", "· Read") in rows
        assert any(row[2] == "◼ END (complete)" for row in rows)
        assert any(row[2] == "↓ Phase 1 · Implement" for row in rows)
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == len(events)
    assert fixture_digest() == before


async def test_feed_phase_labels(tmp_path):
    events = [
        {"type": "user_prompt_submit", "timestamp": stamp(i), "session_id": f"s{i}",
         "prompt": f"This invocation is Phase {i + 1} (X)"}
        for i in range(3)
    ]
    project = make_project(tmp_path, [start(1, stamp(0))], events)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert [row[2] for row in rows_of(table)][1:] == [
            "↓ Phase 1 · Implement", "↓ Phase 2 · Retrospective", "↓ Phase 3",
        ]
        assert rows_of(table)[0][2] == "▶ START"
        assert [row[1] for row in rows_of(table)] == ["M1"] * 4


async def test_feed_stop_row_and_unattributed_milestone(tmp_path):
    events = [{"type": "stop", "timestamp": stamp(5)}]
    project = make_project(tmp_path, [start(1, stamp(10))], events)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert rows_of(table)[0] == ("10:00:05", "-", "stop")


async def test_feed_appends_only_new_events(tmp_path):
    project = make_project(tmp_path, [start(1, stamp(0))], tool_events(2, 1))
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert table.row_count == 3
        first = rows_of(table)
        await pilot.press("r")
        await pilot.pause()
        assert rows_of(table) == first
        write_jsonl(project / ".claude" / LOG, tool_events(1, 3), mode="a")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 4
        assert rows_of(table)[:3] == first
        assert rows_of(table)[3][2] == "· T3"


async def test_feed_never_clears(tmp_path, monkeypatch):
    cleared: list[bool] = []
    original = DataTable.clear
    monkeypatch.setattr(
        DataTable, "clear",
        lambda self, *a, **k: (self.id == "feed" and cleared.append(True)) or original(self, *a, **k),
    )
    project = make_project(tmp_path, [start(1, stamp(0))], tool_events(2, 1))
    app = feed_app(project)
    async with app.run_test() as pilot:
        await open_feed(app, pilot)
        write_jsonl(project / ".claude" / LOG, tool_events(1, 5), mode="a")
        await pilot.press("r")
        await pilot.pause()
        assert cleared == []


async def test_feed_shrinking_stream_removes_no_row(tmp_path):
    project = make_project(tmp_path, [start(1, stamp(0))], tool_events(3, 1))
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        before = rows_of(table)
        assert len(before) == 4
        (project / ".claude" / LOG).write_text("")
        await pilot.press("r")
        await pilot.pause()
        assert rows_of(table) == before


async def test_feed_scroll_follow(tmp_path):
    project = make_project(tmp_path, [start(1, stamp(0))], tool_events(60, 1))
    app = feed_app(project)
    log = project / ".claude" / LOG
    async with app.run_test(size=(80, 20)) as pilot:
        table = await open_feed(app, pilot)
        await pilot.pause()
        assert table.max_scroll_y > 0
        assert table.scroll_y == table.max_scroll_y
        # At the bottom: an append follows it.
        old_max = table.max_scroll_y
        write_jsonl(log, tool_events(5, 100), mode="a")
        await pilot.press("r")
        await pilot.pause()
        await pilot.pause()
        assert table.max_scroll_y > old_max
        assert table.scroll_y == table.max_scroll_y
        # Scrolled up: an append leaves the view alone.
        table.scroll_to(y=0, animate=False)
        await pilot.pause()
        await pilot.press("pagedown")
        await pilot.pause()
        table.scroll_to(y=3, animate=False)
        await pilot.pause()
        assert 0 < table.scroll_y < table.max_scroll_y
        held = table.scroll_y
        write_jsonl(log, tool_events(5, 200), mode="a")
        await pilot.press("r")
        await pilot.pause()
        await pilot.pause()
        assert table.scroll_y == held
        assert table.scroll_y < table.max_scroll_y
        # ctrl+end returns to the bottom; it follows again.
        table.focus()
        await pilot.press("ctrl+end")
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y
        write_jsonl(log, tool_events(5, 300), mode="a")
        await pilot.press("r")
        await pilot.pause()
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y


async def test_feed_missing_claude_one_error_row(tmp_path):
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        message = f".claude directory not found: {tmp_path / '.claude'}"
        assert table.row_count == 1
        assert tuple(table.get_row_at(0)) == ("-", "-", message)
        for _ in range(2):
            await pilot.press("r")
            await pilot.pause()
        assert table.row_count == 1
        # The streams appear: error row stays, events append after it.
        shutil.copytree(FIXTURE / ".claude", tmp_path / ".claude")
        from delta_tui.data import load_feed

        count = len(load_feed(tmp_path))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 + count
        assert tuple(table.get_row_at(0)) == ("-", "-", message)
        # Fail again: a new run appends exactly one more error row.
        shutil.rmtree(tmp_path / ".claude")
        for _ in range(3):
            await pilot.press("r")
            await pilot.pause()
        assert table.row_count == 2 + count
        assert tuple(table.get_row_at(table.row_count - 1)) == ("-", "-", message)


async def test_feed_unreadable_lifecycle_one_row_no_crash(tmp_path):
    (tmp_path / ".claude" / "thread.jsonl").mkdir(parents=True)
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert table.row_count == 1
        assert table.get_row_at(0)[:2] == ["-", "-"]
        assert table.get_row_at(0)[2] != "-"
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_feed_quit_and_escape(monkeypatch):
    calls: list[bool] = []

    async def spy(self):
        calls.append(True)

    monkeypatch.setattr(DeltaTuiApp, "action_quit", spy)
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        await open_feed(app, pilot)
        await pilot.press("q")
        await pilot.pause()
        assert calls == [True]
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)


def spy_screen_intervals(monkeypatch) -> list[tuple]:
    """Record each ``set_interval`` our screens make (Textual makes its own)."""
    from textual.message_pump import MessagePump

    calls: list[tuple] = []
    original = MessagePump.set_interval

    def spy(self, interval, callback=None, *args, **kwargs):
        internal = kwargs.get("name") == "screen_update"  # Screen's own repaint timer
        if isinstance(self, (SelectionScreen, RollupScreen, FeedScreen)) and not internal:
            calls.append((type(self).__name__, interval, callback))
        return original(self, interval, callback, *args, **kwargs)

    monkeypatch.setattr(MessagePump, "set_interval", spy)
    return calls


async def test_no_timers_when_interval_zero_and_manual_refresh_works(tmp_path, monkeypatch):
    calls = spy_screen_intervals(monkeypatch)
    project = make_project(tmp_path, [start(1, stamp(0))], [])
    app = feed_app(project, 0)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = await open_feed(app, pilot)
        assert table.row_count == 1
        write_jsonl(project / ".claude" / LOG, tool_events(1, 2), mode="a")
        await pilot.pause(0.3)
        assert table.row_count == 1
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 2
    assert calls == []


async def test_zero_interval_selection_screen_sets_no_timer(monkeypatch):
    calls = spy_screen_intervals(monkeypatch)
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
    assert calls == []


async def test_positive_interval_one_set_interval_per_screen(tmp_path, monkeypatch):
    calls = spy_screen_intervals(monkeypatch)
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    app = build_app(["--root", str(root), "--refresh-interval", "5"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [(c[0], c[1]) for c in calls] == [("SelectionScreen", 5.0)]
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert [(c[0], c[1]) for c in calls][1:] == [("RollupScreen", 5.0)]
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
        assert [(c[0], c[1]) for c in calls][2:] == [("FeedScreen", 5.0)]
    assert len(calls) == 3
    for (name, _, callback), cls in zip(calls, (SelectionScreen, RollupScreen, FeedScreen)):
        assert name == cls.__name__
        assert callback.__func__ is cls._load


async def test_interval_polls_feed_and_rollup(tmp_path):
    project = make_project(tmp_path, [start(1, stamp(0))], [])
    app = feed_app(project, 0.05)
    async with app.run_test() as pilot:
        await pilot.pause()
        rollup = table_of(app)
        table = await open_feed(app, pilot)
        write_jsonl(project / ".claude" / LOG, tool_events(1, 2), mode="a")
        await pilot.pause(0.4)
        assert table.row_count == 2
        write_jsonl(project / ".claude" / "thread.jsonl", [end(1, stamp(30), 29.5)], mode="a")
        await pilot.pause(0.4)
        assert table.row_count == 3
        await pilot.press("escape")
        await pilot.pause()
        assert rows_of(rollup)[0][:3] == ("1", "complete", "29.5s")


async def test_read_only_under_interval_refresh():
    before = fixture_digest()
    app = feed_app(FIXTURE, 0.05)
    async with app.run_test() as pilot:
        await open_feed(app, pilot)
        await pilot.pause(0.3)
        await pilot.press("r")
        await pilot.pause()
    assert fixture_digest() == before


async def test_cursor_affordances_across_screens():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert browser_table(app).cursor_type == "row"
        await pilot.press("enter")
        await pilot.pause()
        assert table_of(app).cursor_type == "none"
        await pilot.press("f")
        await pilot.pause()
        assert feed_table(app).cursor_type == "none"


async def test_projects_cursor_survives_load_tick_and_clamps(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = browser_table(app)
        await pilot.press("down")
        await pilot.pause()
        assert table.cursor_coordinate.row == 1
        app.screen._load()
        await pilot.pause()
        assert table.cursor_coordinate.row == 1
        shutil.rmtree(root / "beta")
        shutil.rmtree(root / "alpha")
        app.screen._load()
        await pilot.pause()
        assert table.cursor_coordinate.row == 0


def test_restore_cursor_is_not_redefined():
    import inspect

    import delta_tui.app as app_module

    source = inspect.getsource(app_module)
    assert source.count("def _restore_cursor") == 1
    assert "async def main" not in source
    assert not any(word in source for word in ("watchdog", "inotify", "Thread("))
