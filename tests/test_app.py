"""Headless tests for the rollup app (delta_tui.app)."""

from __future__ import annotations

import inspect
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from textual.app import App
from textual.widgets import DataTable

import delta_tui
from delta_tui import app as app_mod
from delta_tui import data
from delta_tui.app import (
    DeltaTuiApp,
    RollupScreen,
    build_app,
    main,
    parse_arguments,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
P1 = "Intro.\n\nThis invocation is Phase 1 (Implement) of the protocol."
COLUMNS = ["M#", "Status", "Duration", "Tools", "Errors", "P1 LLM", "P1 Test",
           "P2 LLM", "P2 Test", "Other"]


def ts(sec: float) -> str:
    return (T0 + timedelta(seconds=sec)).isoformat().replace("+00:00", "Z")


def start(idx, sec):
    return {"event_type": "MILESTONE_START", "milestone_index": idx, "timestamp": ts(sec)}


def end(idx, sec, dur=None, status="complete"):
    rec = {"event_type": "MILESTONE_END", "milestone_index": idx, "status": status,
           "timestamp": ts(sec)}
    if dur is not None:
        rec["duration_seconds"] = dur
    return rec


def tool_use(sec, tid="t1", name="Read", cmd=None):
    rec = {"type": "tool_use", "tool_name": name, "timestamp": ts(sec),
           "session_id": "a", "tool_use_id": tid}
    if cmd is not None:
        rec["tool_input"] = {"command": cmd}
    return rec


def prompt(sec):
    return {"type": "user_prompt_submit", "timestamp": ts(sec), "session_id": "a", "prompt": P1}


def stop(sec):
    return {"type": "stop", "timestamp": ts(sec), "session_id": "a"}


def write_lines(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def make_project(tmp_path: Path, lifecycle, cli=()) -> Path:
    write_lines(tmp_path / ".claude" / "thread.jsonl", lifecycle)
    write_lines(tmp_path / ".claude" / "claude_code_events.jsonl", list(cli))
    return tmp_path


def rows(table: DataTable) -> list[list[str]]:
    return [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


# ----------------------------------------------------------------- structure


async def test_title_and_columns_and_cursor():
    assert DeltaTuiApp.TITLE == "Delta TUI"
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#rollup", DataTable)
        assert isinstance(app.screen, RollupScreen)
        assert table.cursor_type == "none"
        assert [str(c.label) for c in table.columns.values()] == COLUMNS


def test_bindings():
    assert RollupScreen.BINDINGS == [
        ("r", "refresh", "Refresh"),
        ("q", "app.quit", "Quit"),
        ("f", "feed", "Feed"),
        ("escape", "back", "Back"),
    ]


async def test_screen_stores_arguments(tmp_path):
    screen = RollupScreen(tmp_path, "th")
    assert screen.project_dir == tmp_path and screen.thread == "th"
    app = DeltaTuiApp(tmp_path, "th")
    assert app.project_dir == tmp_path and app.thread == "th"


# ----------------------------------------------------------------- fixture


async def test_fixture_rows_and_first_row():
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#rollup", DataTable)
        wins = data.milestone_windows(
            data.read_jsonl(data.resolve_event_sources(FIXTURE)[0])
        )
        assert table.row_count == len(wins) == 3
        assert rows(table)[0] == ["1", "complete", "42.5s", "2", "2", "0s", "0s", "-", "-", "42s"]


async def test_single_screen_pushed():
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert len(app.screen_stack) == 2
        assert isinstance(app.screen_stack[-1], RollupScreen)


async def test_refresh_idempotent_and_picks_up_end(tmp_path):
    project = make_project(tmp_path, [start(1, 0)], [tool_use(5)])
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#rollup", DataTable)
        assert table.row_count == 1
        before = rows(table)
        assert before[0][1] != "complete"
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 and rows(table) == before
        with (project / ".claude" / "thread.jsonl").open("a") as fh:
            fh.write(json.dumps(end(1, 30, 30.0)) + "\n")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1
        assert rows(table)[0][1] == "complete" and rows(table)[0][2] == "30.0s"


async def test_q_reaches_app_quit(monkeypatch):
    calls = []

    async def spy(self):
        calls.append(1)

    monkeypatch.setattr(App, "action_quit", spy)
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert calls == [1]


async def test_missing_claude_degrades_then_recovers(tmp_path):
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#rollup", DataTable)
        got = rows(table)
        assert len(got) == 1 and len(got[0]) == 10
        assert got[0][0] == "-" and got[0][2:] == ["-"] * 8
        assert ".claude" in got[0][1] and str(tmp_path) in got[0][1]
        make_project(tmp_path, [start(1, 0), end(1, 10, 10.0)])
        await pilot.press("r")
        await pilot.pause()
        got = rows(table)
        assert len(got) == 1 and got[0][0] == "1" and got[0][1] == "complete"
        assert not any(".claude" in c for c in got[0])


async def test_unreadable_stream_degrades(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("denied-distinctive-xyz")

    monkeypatch.setattr(data, "load_rollup", boom)
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#rollup", DataTable)
        assert rows(table) == [["-", "denied-distinctive-xyz"] + ["-"] * 8]


async def test_interrupted_window(tmp_path):
    project = make_project(
        tmp_path,
        [start(1, 0), start(2, 20), end(2, 40, 20.0)],
        [tool_use(5, "x"), tool_use(25, "y")],
    )
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(app.screen.query_one("#rollup", DataTable))
        assert got[0][0] == "1" and got[0][1] == "interrupted" and got[0][2] == "-"
        assert got[1][1] == "complete" and got[1][2] == "20.0s"


async def test_non_numeric_duration_renders_dash(tmp_path):
    project = make_project(tmp_path, [start(1, 0), end(1, 12, "12.5")])
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(app.screen.query_one("#rollup", DataTable))
        assert got[0][1] == "complete" and got[0][2] == "-"


# ----------------------------------------------------------------- clock


def _spy(monkeypatch, override_now="keep"):
    seen = []
    real = data.load_rollup

    def spy(project_dir, thread=None, now=None):
        seen.append(now)
        if override_now != "keep":
            now = override_now
        return real(project_dir, thread, now=now)

    monkeypatch.setattr(data, "load_rollup", spy)
    return seen


async def test_now_is_current_aware_time_on_mount_and_refresh(monkeypatch):
    seen = _spy(monkeypatch)
    before = datetime.now(timezone.utc)
    app = DeltaTuiApp(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        mid = datetime.now(timezone.utc)
        await pilot.press("r")
        await pilot.pause()
    after = datetime.now(timezone.utc)
    assert len(seen) == 2
    assert before <= seen[0] <= mid
    assert mid <= seen[1] <= after
    assert all(n.tzinfo is not None for n in seen)


def _open_project(tmp_path):
    cli = [
        prompt(0),
        tool_use(10, "p", "Bash", "pytest -q"),
        {"type": "tool_result", "timestamp": ts(40.6), "session_id": "a", "tool_use_id": "p"},
        stop(100),
    ]
    return make_project(tmp_path, [start(1, 0)], cli)


async def test_open_window_without_clock(tmp_path, monkeypatch):
    _spy(monkeypatch, override_now=None)
    app = DeltaTuiApp(_open_project(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(app.screen.query_one("#rollup", DataTable))
        assert got[0][5:] == ["69s", "31s", "-", "-", "-"]


async def test_open_window_with_clock(tmp_path, monkeypatch):
    cli = [prompt(0), tool_use(30, "p", "Bash", "pytest -q")]
    project = make_project(tmp_path, [start(1, 0)], cli)
    _spy(monkeypatch, override_now=T0 + timedelta(seconds=50.4))
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = rows(app.screen.query_one("#rollup", DataTable))
        assert got == [["1", "P1 Test", "50.4s", "1", "0", "30s", "20s", "-", "-", "0s"]]


# ----------------------------------------------------------------- CLI


def test_parse_arguments():
    args = parse_arguments([])
    assert args.project is None and args.thread is None
    args = parse_arguments(["--project", "/x", "--thread", "t"])
    assert args.project == "/x" and args.thread == "t"
    parser_help = None
    import argparse

    orig = argparse.ArgumentParser.parse_args
    captured = {}

    def grab(self, argv=None, namespace=None):
        captured["parser"] = self
        return orig(self, argv, namespace)

    argparse.ArgumentParser.parse_args = grab
    try:
        parse_arguments([])
    finally:
        argparse.ArgumentParser.parse_args = orig
    parser = captured["parser"]
    assert parser.prog == "deltatui"
    parser_help = {a.dest: a.help for a in parser._actions}
    assert parser_help["project"] == "open this project's rollup directly (default: browse)"
    assert parser_help["thread"] == "named thread stream"


def test_build_app_and_main_sync(monkeypatch):
    built = build_app(["--project", "/some/where", "--thread", "t1"])
    assert isinstance(built, DeltaTuiApp)
    assert built.project_dir == Path("/some/where") and built.thread == "t1"
    assert not inspect.iscoroutinefunction(main)
    ran = []
    monkeypatch.setattr(DeltaTuiApp, "run", lambda self, *a, **k: ran.append(self))
    assert main(["--project", "/p"]) == 0
    assert len(ran) == 1 and ran[0].project_dir == Path("/p")
    assert "sys.exit(main())" in inspect.getsource(app_mod)


def test_no_ui_symbols_exported():
    assert "RollupScreen" not in delta_tui.__all__
    assert "DeltaTuiApp" not in delta_tui.__all__


# ----------------------------------------------------------------- read-only


async def test_running_app_leaves_files_unchanged(tmp_path):
    project = tmp_path / "proj"
    shutil.copytree(FIXTURE, project)
    before = snapshot(tmp_path)
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.pause()
    assert snapshot(tmp_path) == before


# ==========================================================================
# Feed screen, auto-refresh, cursor affordance (milestone 4)
# ==========================================================================

import os  # noqa: E402

from delta_tui.app import PHASE_NAMES, FeedScreen, SelectionScreen  # noqa: E402

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"
P2 = "Intro.\n\nThis invocation is Phase 2 (Finalize) of the protocol."
P3 = "This invocation is Phase 3 (Extra)."
FEED_COLS = ["Time", "M#", "Event"]


def feed_app(project, interval="0", *extra):
    return build_app(
        ["--project", str(project), "--refresh-interval", interval, *extra]
    )


async def open_feed(app, pilot):
    await pilot.pause()
    await pilot.press("f")
    await pilot.pause()
    assert isinstance(app.screen, FeedScreen)
    return app.screen.query_one("#feed", DataTable)


def append_lines(path: Path, lines) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")


def cli_path(project: Path) -> Path:
    return project / ".claude" / "claude_code_events.jsonl"


def many_tools(n, first=1, base=1):
    return [tool_use(base + i, tid=f"t{first + i}", name=f"Tool{first + i}")
            for i in range(n)]


def test_phase_names_constant():
    assert PHASE_NAMES == {1: "Implement", 2: "Retrospective"}


def test_screens_not_exported():
    for name in ("RollupScreen", "SelectionScreen", "FeedScreen"):
        assert name not in delta_tui.__all__
    for name in ("FollowEvent", "attribute_milestone", "build_feed", "load_feed"):
        assert name in delta_tui.__all__


def test_feedscreen_bindings_and_init(tmp_path):
    assert FeedScreen.BINDINGS == [
        ("r", "refresh", "Refresh"),
        ("q", "app.quit", "Quit"),
        ("escape", "app.pop_screen", "Back"),
    ]
    screen = FeedScreen(tmp_path, "th", refresh_interval=2.5)
    assert (screen.project_dir, screen.thread, screen.refresh_interval) == (tmp_path, "th", 2.5)
    assert screen._seen == 0
    assert FeedScreen(tmp_path).refresh_interval == 1.0


async def test_feed_rows_match_events_and_r_is_idempotent():
    events = data.load_feed(FIXTURE)
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert len(app.screen_stack) == 3
        assert table.cursor_type == "none"
        assert [str(c.label) for c in table.columns.values()] == FEED_COLS
        assert table.row_count == len(events) > 0
        before = rows(table)
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == len(events) and rows(table) == before
        first = rows(table)[0]
        assert first[0] == events[0].ts.strftime("%H:%M:%S")
        assert first[1] == "M1" and first[2] == "▶ START"


async def test_feed_event_labels(tmp_path):
    life = [start(1, 0), end(1, 100, 100.0, status="failed")]
    cli = [
        tool_use(1, tid="a", name="Read"),
        {**tool_use(2, tid="b", name="Bash"), "writes": ["/b/tests/test_x.py", "/b/conftest.py"]},
        {"type": "tool_result", "tool_name": "Bash", "is_error": True, "timestamp": ts(3),
         "session_id": "a", "tool_use_id": "b"},
        {"type": "user_prompt_submit", "timestamp": ts(10), "session_id": "p1",
         "prompt": P1},
        {"type": "user_prompt_submit", "timestamp": ts(11), "session_id": "p2",
         "prompt": P2},
        {"type": "user_prompt_submit", "timestamp": ts(12), "session_id": "p3",
         "prompt": P3},
        {"type": "stop", "timestamp": ts(13)},
        tool_use(500, tid="late"),
    ]
    project = make_project(tmp_path, life, cli)
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        got = [(r[1], r[2]) for r in rows(table)]
    assert got == [
        ("M1", "▶ START"),
        ("M1", "· Read"),
        ("M1", "· Bash"),
        ("M1", "✗ Bash"),
        ("M1", "✎ test_x.py, conftest.py"),
        ("M1", "↓ Phase 1 · Implement"),
        ("M1", "↓ Phase 2 · Retrospective"),
        ("M1", "↓ Phase 3"),
        ("M1", "stop"),
        ("M1", "◼ END (failed)"),
        ("-", "· Read"),
    ]


async def test_f_pushes_feed_from_rollup_and_escape_returns():
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        await pilot.press("f")
        await pilot.pause()
        feed = app.screen
        assert isinstance(feed, FeedScreen)
        assert feed.project_dir == FIXTURE and feed.refresh_interval == 0.0
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)


async def test_feed_receives_thread(tmp_path):
    write_lines(tmp_path / ".claude" / "one.jsonl", [start(1, 0)])
    write_lines(tmp_path / ".claude" / "two.jsonl", [start(7, 0)])
    write_lines(cli_path(tmp_path), [])
    app = feed_app(tmp_path, "0", "--thread", "one")
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert rows(table)[0][1] == "M1"
        assert app.screen.thread == "one"


async def test_q_on_feed_reaches_app_quit(monkeypatch):
    calls = []

    async def spy(self):
        calls.append(1)

    monkeypatch.setattr(App, "action_quit", spy)
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        await open_feed(app, pilot)
        await pilot.press("q")
        await pilot.pause()
        assert calls == [1]


async def test_feed_is_append_only_and_shrink_removes_nothing(tmp_path):
    project = make_project(tmp_path, [start(1, 0)], many_tools(3))
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert table.row_count == 4
        before = rows(table)
        cli_path(project).write_text("")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 4 and rows(table) == before
        # growth after the shrink appends only the unseen tail
        append_lines(cli_path(project), many_tools(5, first=10, base=50))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 4 + 5
        assert rows(table)[:4] == before


async def test_feed_appends_only_new_events(tmp_path):
    project = make_project(tmp_path, [start(1, 0)], many_tools(2))
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        before = rows(table)
        append_lines(cli_path(project), [tool_use(30, tid="n", name="Newest")])
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 4
        assert rows(table)[:3] == before
        assert rows(table)[3][2] == "· Newest"


async def test_feed_never_clears(tmp_path, monkeypatch):
    project = make_project(tmp_path, [start(1, 0)], many_tools(2))
    cleared = []
    orig = DataTable.clear
    monkeypatch.setattr(DataTable, "clear",
                        lambda self, *a, **k: (cleared.append(self.id), orig(self, *a, **k))[1])
    app = feed_app(project)
    async with app.run_test() as pilot:
        await open_feed(app, pilot)
        await pilot.press("r")
        await pilot.pause()
    assert "feed" not in cleared


# ------------------------------------------------------------- scroll follow


async def test_feed_follows_bottom_and_preserves_scroll(tmp_path):
    project = make_project(tmp_path, [start(1, 0)], many_tools(60))
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        await pilot.pause()
        assert table.max_scroll_y > 0
        assert table.scroll_y == table.max_scroll_y

        append_lines(cli_path(project), many_tools(5, first=100, base=100))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 66
        assert table.scroll_y == table.max_scroll_y

        # scroll up one line (the table has no cursor, so drive the widget's own up)
        table.scroll_up(animate=False)
        await pilot.pause()
        held = table.scroll_y
        assert held < table.max_scroll_y
        append_lines(cli_path(project), many_tools(5, first=200, base=200))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 71
        assert table.scroll_y == held and table.scroll_y < table.max_scroll_y

        await pilot.press("ctrl+end")
        await pilot.pause()
        assert table.scroll_y == table.max_scroll_y
        append_lines(cli_path(project), many_tools(5, first=300, base=300))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 76
        assert table.scroll_y == table.max_scroll_y


async def test_up_key_leaves_scroll_when_appended(tmp_path):
    project = make_project(tmp_path, [start(1, 0)], many_tools(60))
    app = feed_app(project)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        await pilot.pause()
        table.focus()
        await pilot.press("up", "up", "up")
        await pilot.pause()
        held = table.scroll_y
        assert held < table.max_scroll_y
        append_lines(cli_path(project), many_tools(5, first=100, base=100))
        await pilot.press("r")
        await pilot.pause()
        assert table.scroll_y == held


# -------------------------------------------------------------- error rows


async def test_missing_claude_one_row_then_stream_appears(tmp_path):
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert table.row_count == 1
        err = rows(table)[0]
        assert err[:2] == ["-", "-"] and ".claude" in err[2]
        await pilot.press("r")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1

        shutil.copytree(FIXTURE / ".claude", tmp_path / ".claude")
        n = len(data.load_feed(tmp_path))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 + n
        assert rows(table)[0] == err


async def test_fail_succeed_fail_twice(tmp_path):
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert table.row_count == 1
        shutil.copytree(FIXTURE / ".claude", tmp_path / ".claude")
        n = len(data.load_feed(tmp_path))
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 + n
        shutil.rmtree(tmp_path / ".claude")
        await pilot.press("r")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 + n + 1
        assert ".claude" in rows(table)[-1][2]


async def test_unreadable_lifecycle_stream_one_row(tmp_path):
    (tmp_path / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert table.row_count == 1
        got = rows(table)[0]
        assert got[:2] == ["-", "-"] and got[2] != ""
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1


async def test_oserror_from_load_feed_degrades(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("denied-distinctive-feed")

    monkeypatch.setattr(data, "load_feed", boom)
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(app, pilot)
        assert rows(table) == [["-", "-", "denied-distinctive-feed"]]


# -------------------------------------------------------------- auto-refresh


def spy_intervals(monkeypatch):
    calls = []
    orig = Screen.set_interval

    def spy(self, interval, callback=None, *a, **k):
        if getattr(callback, "__name__", "") == "_load":  # Textual schedules its own
            calls.append((type(self), interval, callback))
        return orig(self, interval, callback, *a, **k)

    monkeypatch.setattr(Screen, "set_interval", spy)
    return calls


from textual.screen import Screen  # noqa: E402


async def test_interval_zero_schedules_nothing_and_r_works(tmp_path, monkeypatch):
    calls = spy_intervals(monkeypatch)
    project = make_project(tmp_path, [start(1, 0)], many_tools(1))
    app = feed_app(project, "0")
    async with app.run_test() as pilot:
        await pilot.pause()
        rtable = app.screen.query_one("#rollup", DataTable)
        assert rtable.row_count == 1
        await pilot.press("f")
        await pilot.pause()
        table = app.screen.query_one("#feed", DataTable)
        assert table.row_count == 2
        append_lines(cli_path(project), many_tools(1, first=9, base=9))
        await pilot.pause(0.3)
        assert table.row_count == 2
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 3
    assert calls == []


async def test_positive_interval_one_timer_per_screen(monkeypatch):
    calls = spy_intervals(monkeypatch)
    app = build_app(["--root", str(SAMPLE_ROOT), "--refresh-interval", "5"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [c[0] for c in calls] == [SelectionScreen]
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert [c[0] for c in calls] == [SelectionScreen, RollupScreen]
        await pilot.press("f")
        await pilot.pause()
        assert isinstance(app.screen, FeedScreen)
    assert [c[0] for c in calls] == [SelectionScreen, RollupScreen, FeedScreen]
    for screen_type, interval, callback in calls:
        assert interval == 5
        assert callback.__name__ == "_load" and isinstance(callback.__self__, screen_type)


async def test_interval_tick_appends_to_feed_and_refreshes_rollup(tmp_path):
    project = make_project(tmp_path, [start(1, 0)], many_tools(1))
    app = feed_app(project, "0.05")
    async with app.run_test() as pilot:
        await pilot.pause()
        rtable = app.screen.query_one("#rollup", DataTable)
        assert rows(rtable)[0][3] == "1"
        await pilot.press("f")
        await pilot.pause()
        table = app.screen.query_one("#feed", DataTable)
        assert table.row_count == 2
        append_lines(cli_path(project), many_tools(1, first=9, base=9))
        await pilot.pause(0.4)
        assert table.row_count == 3
        await pilot.press("escape")
        await pilot.pause()
        append_lines(cli_path(project), many_tools(1, first=10, base=10))
        await pilot.pause(0.4)
        assert rows(app.screen.query_one("#rollup", DataTable))[0][3] == "3"


async def test_interval_refresh_is_read_only(tmp_path):
    proj = tmp_path / "proj"
    shutil.copytree(FIXTURE, proj)
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    # pin distinctive mtimes so a rewrite would show
    for p in tmp_path.rglob("*"):
        if p.is_file():
            os.utime(p, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))

    def state():
        return {
            str(p): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(tmp_path.rglob("*"))
            if p.is_file()
        }

    before = state()
    assert before
    app = feed_app(proj, "0.05")
    async with app.run_test() as pilot:
        await pilot.pause(0.3)
        await pilot.press("r")
        await pilot.press("f")
        await pilot.pause(0.3)
        await pilot.press("r")
        await pilot.pause()
    app = build_app(["--root", str(root), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause(0.3)
        await pilot.press("r")
        await pilot.pause()
    assert state() == before


# --------------------------------------------------------- cursor affordance


async def test_cursor_affordances(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    app = build_app(["--root", str(root), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        projects = app.screen.query_one("#projects", DataTable)
        assert projects.cursor_type == "row"
        assert projects.row_count >= 2
        await pilot.press("down")
        await pilot.pause()
        assert projects.cursor_coordinate.row == 1
        app.screen._load()
        await pilot.pause()
        assert projects.cursor_coordinate.row == 1
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.query_one("#rollup", DataTable).cursor_type == "none"
        await pilot.press("f")
        await pilot.pause()
        assert app.screen.query_one("#feed", DataTable).cursor_type == "none"
