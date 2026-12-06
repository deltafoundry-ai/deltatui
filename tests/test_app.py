"""Headless tests for the rollup app (delta_tui/app.py)."""

from __future__ import annotations

import inspect
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.text import Text
from textual.screen import Screen
from textual.widgets import DataTable

import delta_tui.app as app_module
import delta_tui.data as delta_data
from delta_tui.app import (
    PHASE_NAMES,
    DeltaTuiApp,
    FeedScreen,
    RollupScreen,
    SelectionScreen,
    build_app,
    main,
    parse_arguments,
)
from delta_tui.data import load_feed, load_rollup, milestone_windows, read_jsonl

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
COLUMNS = ["M#", "Status", "Duration", "Tools", "Errors", "P1 LLM", "P1 Test", "P2 LLM", "P2 Test", "Other"]


# ----------------------------------------------------------------------------- helpers


def iso(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def start(index: int, s: float) -> dict:
    return {"event_type": "MILESTONE_START", "milestone_index": index, "timestamp": iso(s)}


def end(index: int, s: float, duration=None, status: str = "complete") -> dict:
    rec = {"event_type": "MILESTONE_END", "milestone_index": index, "status": status, "timestamp": iso(s)}
    if duration is not None:
        rec["duration_seconds"] = duration
    return rec


def prompt(s: float, n: int, sid: str = "a") -> dict:
    return {
        "type": "user_prompt_submit",
        "timestamp": iso(s),
        "session_id": sid,
        "prompt": f"This invocation is Phase {n} (X).",
    }


def use(s: float, tid: str, cmd: str | None = None, sid: str = "a") -> dict:
    rec = {
        "type": "tool_use",
        "timestamp": iso(s),
        "session_id": sid,
        "tool_use_id": tid,
        "tool_name": "Bash" if cmd else "Read",
        "tool_input": {"command": cmd} if cmd else {"file_path": "x"},
    }
    return rec


def stop(s: float, sid: str = "a") -> dict:
    return {"type": "stop", "timestamp": iso(s), "session_id": sid}


def write_jsonl(path: Path, records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def make_project(root: Path, lifecycle, events=()) -> Path:
    write_jsonl(root / ".claude" / "life.jsonl", lifecycle)
    write_jsonl(root / ".claude" / "claude_code_events.jsonl", list(events))
    return root


def cell(value) -> str:
    return value.plain if isinstance(value, Text) else str(value)


def rows(table: DataTable) -> list[list[str]]:
    return [[cell(c) for c in table.get_row_at(i)] for i in range(table.row_count)]


def table_of(app: DeltaTuiApp) -> DataTable:
    return app.screen.query_one("#rollup", DataTable)


def now_spy(monkeypatch, fixed: datetime | None | str = "real"):
    """Wrap ``load_rollup`` in the app module; record each ``now`` it receives.

    ``fixed``: ``"real"`` passes the app's own ``now`` through; otherwise it replaces it.
    """
    seen: list[datetime | None] = []

    def wrapper(project_dir, thread=None, now=None):
        seen.append(now)
        return load_rollup(project_dir, thread, now=now if fixed == "real" else fixed)

    monkeypatch.setattr(app_module, "load_rollup", wrapper)
    return seen


# ----------------------------------------------------------------------------- static contract


def test_title():
    assert DeltaTuiApp.TITLE == "Delta TUI"


def test_bindings_quit_is_app_quit():
    assert ("r", "refresh", "Refresh") in RollupScreen.BINDINGS
    assert ("q", "app.quit", "Quit") in RollupScreen.BINDINGS


def test_parse_arguments_defaults_and_flags():
    args = parse_arguments([])
    assert args.project is None
    assert args.thread is None
    args = parse_arguments(["--project", "/p", "--thread", "t"])
    assert (args.project, args.thread) == ("/p", "t")


def test_parse_arguments_help_strings(capsys):
    with pytest.raises(SystemExit):
        parse_arguments(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "usage: deltatui" in out
    assert "open this project's rollup directly (default: browse)" in out
    assert "named thread stream" in out


def test_parse_arguments_none_reads_sys_argv(monkeypatch):
    monkeypatch.setattr("sys.argv", ["deltatui", "--thread", "from-argv"])
    assert parse_arguments().thread == "from-argv"


def test_build_app():
    app = build_app(["--project", "somewhere", "--thread", "t"])
    assert isinstance(app, DeltaTuiApp)
    assert app.project_dir == Path("somewhere")
    assert app.thread == "t"


def test_main_is_sync_and_returns_zero(monkeypatch):
    assert not inspect.iscoroutinefunction(main)
    ran = []
    monkeypatch.setattr(DeltaTuiApp, "run", lambda self, *a, **k: ran.append(self.project_dir))
    assert main(["--project", "zzz"]) == 0
    assert ran == [Path("zzz")]


def test_init_forwards_kwargs():
    app = DeltaTuiApp(Path("."), None, ansi_color=True)
    assert app.ansi_color is True


# ----------------------------------------------------------------------------- app, headless


async def test_mount_rows_columns_and_cursor():  # (65), (71)
    expected = len(milestone_windows(read_jsonl(FIXTURE / ".claude" / "sample-thread.jsonl")))
    assert expected == 3
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert isinstance(app.screen, RollupScreen)
        assert table.row_count == expected
        assert [str(c.label) for c in table.columns.values()] == COLUMNS
        assert table.cursor_type == "none"
        assert rows(table)[0] == ["1", "complete", "42.5s", "2", "2", "0s", "0s", "-", "-", "42s"]


async def test_thread_is_passed_through():
    app = DeltaTuiApp(FIXTURE, "sample-thread")
    async with app.run_test() as pilot:
        await pilot.pause()
        assert app.screen.thread == "sample-thread"
        assert table_of(app).row_count == 3
    app = DeltaTuiApp(FIXTURE, "no-such-thread")
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        assert "no-such-thread.jsonl" in rows(table)[0][1]


async def test_refresh_is_idempotent_and_shows_appended_end(tmp_path):  # (66)
    project = make_project(tmp_path, [start(1, 0)], [prompt(0, 1), stop(20)])
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        before = rows(table)[0]
        assert before[1] != "complete" and before[2] == "-"
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1
        assert rows(table)[0] == before

        with open(project / ".claude" / "life.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(end(1, 30, duration=30.0)) + "\n")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1
        row = rows(table)[0]
        assert row[1] == "complete"
        assert row[2] == "30.0s"
        assert row != before


async def test_refresh_on_fixture_keeps_row_count():
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        first = rows(table)
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 3
        assert rows(table)[0] == first[0]


async def test_q_reaches_app_action_quit(monkeypatch):  # (67)
    calls: list[int] = []

    async def spy(self):
        calls.append(1)

    monkeypatch.setattr(DeltaTuiApp, "action_quit", spy)
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert calls == []
        await pilot.press("q")
        await pilot.pause()
        assert calls == [1]


async def test_r_does_not_reach_quit(monkeypatch):
    calls: list[int] = []

    async def spy(self):
        calls.append(1)

    monkeypatch.setattr(DeltaTuiApp, "action_quit", spy)
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
        assert calls == []


async def test_missing_claude_dir_single_explanatory_row(tmp_path):  # (68)
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        raw = table.get_row_at(0)
        assert isinstance(raw[1], Text)
        assert raw[0] == "-" and all(c == "-" for c in raw[2:])
        assert len(raw) == 10
        assert raw[1].plain == f".claude directory not found: {tmp_path / '.claude'}"
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_markup_path_renders_as_written(tmp_path):  # (68)
    project = tmp_path / "a[/x]b"  # "/" splits it: the path does not exist, which is the point
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        status = table.get_row_at(0)[1]
        assert isinstance(status, Text)
        assert status.plain == f".claude directory not found: {project / '.claude'}"
        assert "[/x]" in status.plain
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_stream_appearing_replaces_error_row(tmp_path):  # (68)
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        assert "not found" in rows(table)[0][1]
        make_project(tmp_path, [start(1, 0), end(1, 10, duration=10.0), start(2, 20), end(2, 40, duration=20.0)])
        await pilot.press("r")
        await pilot.pause()
        got = rows(table)
        assert [r[0] for r in got] == ["1", "2"]
        assert all("not found" not in cell for r in got for cell in r)


async def test_unreadable_stream_degrades(tmp_path):  # directory where a stream file should be: OSError
    claude = tmp_path / ".claude"
    claude.mkdir()
    write_jsonl(claude / "life.jsonl", [start(1, 0)])
    (claude / "claude_code_events.jsonl").mkdir()
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = table_of(app)
        assert table.row_count == 1
        raw = table.get_row_at(0)
        assert isinstance(raw[1], Text)
        assert raw[0] == "-" and all(c == "-" for c in raw[2:])
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_interrupted_window_row(tmp_path):  # (69)
    life = [start(1, 0), start(2, 20), end(2, 40, duration=20.0)]
    events = [use(5, "t1"), use(25, "t2")]
    project = make_project(tmp_path, life, events)
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(table_of(app))
        assert len(got) == 2
        assert got[0][0] == "1"
        assert got[0][1] == "interrupted"
        assert got[0][2] == "-"
        assert got[1][1] == "complete"
        assert got[1][2] == "20.0s"


async def test_non_numeric_duration_renders_dash(tmp_path):  # (70)
    project = make_project(tmp_path, [start(1, 0), end(1, 12, duration="12.5")])
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(table_of(app))
        assert got[0][1] == "complete"
        assert got[0][2] == "-"
    assert DeltaTuiApp.TITLE == "Delta TUI"


async def test_open_window_no_activity_phase_times(tmp_path, monkeypatch):  # (72)
    result = {"type": "tool_result", "timestamp": iso(40.6), "session_id": "a", "tool_use_id": "t"}
    events = [prompt(0, 1), use(10, "t", cmd="pytest -q"), result, stop(100)]
    # the real app always passes a clock; this case is read "without a clock"
    now_spy(monkeypatch, fixed=None)
    project = make_project(tmp_path, [start(1, 0)], events)
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(table_of(app))
    assert got[0][1] == "(open)"
    assert got[0][2] == "-"
    assert got[0][5:] == ["69s", "31s", "-", "-", "-"]


async def test_now_is_current_aware_time_on_mount_and_refresh(monkeypatch):  # (73)
    seen = now_spy(monkeypatch)
    before = datetime.now(timezone.utc)
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        mid = datetime.now(timezone.utc)
        assert len(seen) == 1
        await pilot.press("r")
        await pilot.pause()
        after = datetime.now(timezone.utc)
    assert len(seen) == 2
    for value in seen:
        assert value.tzinfo is not None and value.utcoffset() == timedelta(0)
    assert before <= seen[0] <= mid
    assert mid <= seen[1] <= after
    assert seen[0] < seen[1]  # taken freshly on every call


async def test_live_row_under_activity(tmp_path, monkeypatch):  # (73)
    events = [prompt(0, 1), use(30, "t", cmd="pytest -q")]
    now_spy(monkeypatch, fixed=T0 + timedelta(seconds=50.4))
    project = make_project(tmp_path, [start(1, 0)], events)
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(table_of(app))
    assert got == [["1", "P1 Test", "50.4s", "1", "0", "30s", "20s", "-", "-", "0s"]]


async def test_running_the_app_leaves_files_unchanged(tmp_path):
    copy = tmp_path / "copy"
    shutil.copytree(FIXTURE, copy)

    def snapshot() -> dict[str, bytes | None]:
        return {
            str(p.relative_to(copy)): (p.read_bytes() if p.is_file() else None)
            for p in sorted(copy.rglob("*"))
        }

    before = snapshot()
    assert any(v for v in before.values())
    app = DeltaTuiApp(copy)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
    assert snapshot() == before


def test_source_has_no_watchers_or_threads():
    source = Path(app_module.__file__).read_text(encoding="utf-8")
    # M3: SelectionScreen owns the one prescribed ``set_interval``; the rest stay banned.
    for banned in ("watchdog", "inotify", "threading"):
        assert banned not in source


# ----------------------------------------------------------------------------- feed screen (M4)

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


def feed_table(app: DeltaTuiApp) -> DataTable:
    return app.screen.query_one("#feed", DataTable)


def tree_state(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def append_events(project: Path, records) -> None:
    with open(project / ".claude" / "claude_code_events.jsonl", "a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


async def open_feed(pilot, app) -> DataTable:
    await pilot.pause()
    await pilot.press("f")
    await pilot.pause()
    assert isinstance(app.screen, FeedScreen)
    return feed_table(app)


def test_static_feed_contract():  # (39)
    assert [b[0] for b in RollupScreen.BINDINGS] == ["r", "q", "f", "escape"]
    assert ("f", "feed", "Feed") in RollupScreen.BINDINGS
    assert ("escape", "app.pop_screen", "Back") in FeedScreen.BINDINGS
    assert ("q", "app.quit", "Quit") in FeedScreen.BINDINGS
    assert PHASE_NAMES == {1: "Implement", 2: "Retrospective"}
    screen = FeedScreen(Path("p"), "t", refresh_interval=2.5)
    assert (screen.project_dir, screen.thread, screen.refresh_interval) == (Path("p"), "t", 2.5)
    assert screen._seen == 0 and screen._timer is None


async def test_feed_rows_idempotent_refresh_and_columns():  # (39)
    app = DeltaTuiApp(FIXTURE, refresh_interval=0)
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        expected = load_feed(FIXTURE)
        assert table.row_count == len(expected) > 0
        assert [str(c.label) for c in table.columns.values()] == ["Time", "M#", "Event"]
        assert table.cursor_type == "none"
        first = rows(table)
        assert first[0] == [expected[0].ts.strftime("%H:%M:%S"), "M1", "▶ START"]
        assert any(r[2] == "✗ Edit" for r in first)
        assert any(r[2] == "◼ END (complete)" for r in first)
        await pilot.press("r")
        await pilot.pause()
        assert rows(table) == first
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)


async def test_q_on_feed_reaches_app_action_quit(monkeypatch):  # (39)
    calls: list[int] = []

    async def spy(self):
        calls.append(1)

    monkeypatch.setattr(DeltaTuiApp, "action_quit", spy)
    app = DeltaTuiApp(FIXTURE, refresh_interval=0)
    async with app.run_test() as pilot:
        await open_feed(pilot, app)
        assert calls == []
        await pilot.press("q")
        await pilot.pause()
        assert calls == [1]


async def test_prompt_and_write_rendering(tmp_path):  # (40)
    bashw = use(5, "w", cmd="make")
    bashw["writes"] = ["/b/tests/test_x.py", "/b/conftest.py"]
    ok = {"type": "tool_result", "timestamp": iso(6), "session_id": "a", "tool_use_id": "w"}
    project = make_project(
        tmp_path, [start(1, 0)],
        [prompt(1, 1, "a"), prompt(2, 2, "b"), prompt(3, 3, "c"), bashw, ok],
    )
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        events = [r[2] for r in rows(table)]
        assert events == [
            "▶ START", "↓ Phase 1 · Implement", "↓ Phase 2 · Retrospective", "↓ Phase 3",
            "· Bash", "✎ test_x.py, conftest.py",
        ]
        assert [r[1] for r in rows(table)] == ["M1"] * 6


async def test_shrinking_stream_removes_no_row(tmp_path):  # (41)
    project = make_project(tmp_path, [start(1, 0)], [prompt(1, 1), use(2, "t1"), stop(3)])
    log = project / ".claude" / "claude_code_events.jsonl"
    full = log.read_bytes()
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        before = rows(table)
        assert len(before) == 4
        log.write_bytes(b"")
        await pilot.press("r")
        await pilot.pause()
        assert rows(table) == before
        log.write_bytes(full)
        await pilot.press("r")
        await pilot.pause()
        assert rows(table) == before
        append_events(project, [use(10, "t2")])
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 5 and rows(table)[:4] == before


async def test_feed_never_clears_table(tmp_path, monkeypatch):
    project = make_project(tmp_path, [start(1, 0)], [use(1, "t1")])
    cleared: list[int] = []
    orig = DataTable.clear
    monkeypatch.setattr(DataTable, "clear", lambda self, *a, **k: cleared.append(1) or orig(self, *a, **k))
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test() as pilot:
        await open_feed(pilot, app)
        cleared.clear()  # the rollup's own table.clear() is not the feed's
        append_events(project, [use(5, "t2")])
        await pilot.press("r")
        await pilot.pause()
        assert cleared == []
        assert app.screen._seen == 3


async def test_scroll_follows_bottom(tmp_path):  # (43)
    project = make_project(tmp_path, [start(1, 0)], [use(i + 1, f"t{i}") for i in range(60)])
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        await pilot.pause()
        assert table.max_scroll_y > 0
        assert table.scroll_y == table.max_scroll_y
        old_max = table.max_scroll_y

        append_events(project, [use(100 + i, f"n{i}") for i in range(5)])
        await pilot.press("r")
        await pilot.pause()
        assert table.max_scroll_y > old_max
        assert table.scroll_y == table.max_scroll_y

        await pilot.press("up")
        await pilot.pause()
        held = table.scroll_y
        assert held < table.max_scroll_y
        append_events(project, [use(200 + i, f"m{i}") for i in range(5)])
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y == held
        assert table.scroll_y < table.max_scroll_y

        await pilot.press("ctrl+end")
        await pilot.pause()
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y
        append_events(project, [use(300 + i, f"k{i}") for i in range(5)])
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y


async def test_missing_claude_single_error_row_and_markup_path(tmp_path):  # (44)
    project = tmp_path / "a[" / "x]b"  # the path text holds a closing markup tag, `[/x]`
    project.mkdir(parents=True)
    assert "[/x]" in str(project)
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        assert table.row_count == 1
        row = table.get_row_at(0)
        assert row[0] == "-" and row[1] == "-"
        assert isinstance(row[2], Text)
        assert str(project / ".claude") in row[2].plain
        for _ in range(2):
            await pilot.press("r")
            await pilot.pause()
        assert table.row_count == 1


async def test_stream_appears_then_fail_succeed_fail(tmp_path):  # (45) (46)
    project = tmp_path / "p"
    project.mkdir()
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        assert table.row_count == 1
        shutil.copytree(FIXTURE / ".claude", project / ".claude")
        n = len(load_feed(project))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 + n
        assert isinstance(table.get_row_at(0)[2], Text)
        shutil.rmtree(project / ".claude")
        for _ in range(2):
            await pilot.press("r")
            await pilot.pause()
        assert table.row_count == 1 + n + 1
        assert isinstance(table.get_row_at(n + 1)[2], Text)


async def test_unreadable_lifecycle_one_row(tmp_path):  # (47)
    project = tmp_path / "p"
    (project / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    app = DeltaTuiApp(project, refresh_interval=0)
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        assert table.row_count == 1
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


# ----------------------------------------------------------------------------- auto-refresh (M4)


@pytest.fixture
def set_interval_spy(monkeypatch):
    calls: list[tuple[type, float, object]] = []
    orig = Screen.set_interval

    def spy(self, interval, callback=None, *a, **k):
        calls.append((type(self), interval, callback))
        return orig(self, interval, callback, *a, **k)

    monkeypatch.setattr(Screen, "set_interval", spy)
    return calls


def browse_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


async def test_interval_zero_schedules_nothing(tmp_path, set_interval_spy):  # (48)
    root = browse_root(tmp_path)
    app = build_app(["--root", str(root), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen) and app.screen._timer is None
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen) and app.screen._timer is None
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen) and app.screen._timer is None
        await pilot.press("r")
        await pilot.pause()
    app = build_app(["--project", str(FIXTURE), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        table = await open_feed(pilot, app)
        assert app.screen._timer is None and table.row_count > 0
    assert [c for c in set_interval_spy if getattr(c[2], "__name__", "") == "_load"] == []


async def test_positive_interval_one_timer_per_screen(tmp_path, set_interval_spy):  # (49)
    root = browse_root(tmp_path)
    app = build_app(["--root", str(root), "--refresh-interval", "30"])
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("f")
        await pilot.pause()
    loaded = [c for c in set_interval_spy if getattr(c[2], "__name__", "") == "_load"]
    by_type = {t: [(i, c) for tt, i, c in loaded if tt is t] for t in (SelectionScreen, RollupScreen, FeedScreen)}
    for screen_type, calls in by_type.items():
        assert len(calls) == 1, screen_type
        assert calls[0][0] == 30
        assert calls[0][1].__name__ == "_load"
        assert calls[0][1].__self__.__class__ is screen_type


def count_loads(monkeypatch, cls) -> list[int]:
    counter: list[int] = []
    orig = cls._load

    def wrapped(self):
        counter.append(1)
        return orig(self)

    monkeypatch.setattr(cls, "_load", wrapped)
    return counter


async def test_covered_browser_rereads_nothing(tmp_path, monkeypatch):  # (49)
    root = browse_root(tmp_path)
    loads = count_loads(monkeypatch, SelectionScreen)
    app = build_app(["--root", str(root), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        assert len(loads) >= 2  # the timer is live while the browser is active
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        frozen = len(loads)
        await pilot.pause(0.3)
        assert len(loads) == frozen
        await pilot.press("escape")
        await pilot.pause(0.3)
        assert isinstance(app.screen, SelectionScreen)
        assert len(loads) > frozen


async def test_covered_rollup_rereads_nothing(monkeypatch):  # (49)
    loads = count_loads(monkeypatch, RollupScreen)
    app = DeltaTuiApp(FIXTURE, refresh_interval=0.05)
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        assert len(loads) >= 2
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
        frozen = len(loads)
        await pilot.pause(0.3)
        assert len(loads) == frozen
        await pilot.press("escape")
        await pilot.pause(0.3)
        assert isinstance(app.screen, RollupScreen)
        assert len(loads) > frozen


async def test_covered_feed_pauses_too(monkeypatch):
    loads = count_loads(monkeypatch, FeedScreen)
    app = DeltaTuiApp(FIXTURE, refresh_interval=0.05)
    async with app.run_test() as pilot:
        await open_feed(pilot, app)
        await pilot.pause(0.2)
        assert len(loads) >= 2
        app.push_screen(RollupScreen(FIXTURE, refresh_interval=0))
        await pilot.pause()
        frozen = len(loads)
        await pilot.pause(0.3)
        assert len(loads) == frozen
        app.pop_screen()
        await pilot.pause(0.3)
        assert len(loads) > frozen


async def test_interval_refresh_is_read_only(tmp_path):  # (50)
    run = tmp_path / "run"
    shutil.copytree(FIXTURE, run)
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    before_run, before_root = tree_state(run), tree_state(root)
    assert before_run and before_root

    app = DeltaTuiApp(run, refresh_interval=0.05)
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        await pilot.press("r")
        await pilot.pause()
    app = DeltaTuiApp(run, refresh_interval=0.05)
    async with app.run_test() as pilot:
        await open_feed(pilot, app)
        await pilot.pause(0.2)
        await pilot.press("r")
        await pilot.pause()
    app = build_app(["--root", str(root), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause(0.2)
        await pilot.press("r")
        await pilot.pause()
    assert tree_state(run) == before_run
    assert tree_state(root) == before_root


def test_sources_name_no_watcher_dependency():  # (51)
    for module in (app_module, delta_data):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "watchdog" not in source and "inotify" not in source


async def test_cursor_affordance(tmp_path):  # (52)
    root = browse_root(tmp_path)
    app = build_app(["--root", str(root), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        projects = app.screen.query_one("#projects", DataTable)
        assert projects.cursor_type == "row"
        assert projects.row_count == 2
        await pilot.press("down")
        assert projects.cursor_coordinate.row == 1
        app.screen._load()
        assert projects.cursor_coordinate.row == 1
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("#rollup", DataTable).cursor_type == "none"
        await pilot.press("f")
        await pilot.pause()
        assert feed_table(app).cursor_type == "none"
