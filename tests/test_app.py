"""Headless tests of the app. Numbers in names are the carried cases."""

import inspect
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.text import Text
from textual.app import App
from textual.widgets import DataTable, Footer, Header

import delta_tui
import delta_tui.app
from textual.coordinate import Coordinate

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
from delta_tui.data import load_rollup, milestone_windows, read_jsonl

FIXTURE = Path(__file__).parent / "fixtures" / "sample_run"
SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
HEADERS = [
    "M#",
    "Status",
    "Duration",
    "Tools",
    "Errors",
    "P1 LLM",
    "P1 Test",
    "P2 LLM",
    "P2 Test",
    "Other",
]


# --- synthetic streams ------------------------------------------------------


def stamp(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat()


def start(index, seconds):
    return {
        "event_type": "MILESTONE_START",
        "milestone_index": index,
        "timestamp": stamp(seconds),
    }


def finish(index, seconds, status="complete", duration=1.0):
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": index,
        "timestamp": stamp(seconds),
        "status": status,
        "duration_seconds": duration,
    }


def hook(kind, seconds, **fields):
    return {"type": kind, "timestamp": stamp(seconds), "session_id": "a", **fields}


def phase_one(seconds):
    return hook(
        "user_prompt_submit",
        seconds,
        prompt="This invocation is Phase 1 (Implement) of the protocol.",
    )


def pytest_call(seconds):
    return hook(
        "tool_use",
        seconds,
        tool_name="Bash",
        tool_use_id="t1",
        tool_input={"command": ".venv/bin/pytest -q"},
    )


def append(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def project(root, lifecycle, events=(), name="thread"):
    append(root / ".claude" / f"{name}.jsonl", *lifecycle)
    append(root / ".claude" / "claude_code_events.jsonl", *events)
    return root


# --- reading the screen -----------------------------------------------------


def table_of(app):
    return app.screen.query_one("#rollup", DataTable)


def cells(table, row):
    return [
        cell.plain if isinstance(cell, Text) else cell
        for cell in table.get_row_at(row)
    ]


def rows(app):
    table = table_of(app)
    return [cells(table, number) for number in range(table.row_count)]


def spy_load(monkeypatch, **override):
    """Record each ``now`` the app passes; ``override`` replaces it."""
    seen = []

    def spy(project_dir, thread=None, now=None):
        seen.append(now)
        return load_rollup(project_dir, thread, **{"now": now, **override})

    monkeypatch.setattr(delta_tui.app, "load_rollup", spy)
    return seen


# --- the screen -------------------------------------------------------------


async def test_app_pushes_rollup_screen_with_inert_table():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == FIXTURE
        assert app.screen.thread is None
        assert table_of(app).cursor_type == "none"
        order = [
            type(widget)
            for widget in app.screen.children
            if isinstance(widget, (Header, DataTable, Footer))
        ]
        assert order == [Header, DataTable, Footer]


async def test_65_row_count_is_the_window_count():
    stream = read_jsonl(FIXTURE / ".claude" / "sample-thread.jsonl")
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert table_of(app).row_count == len(milestone_windows(stream)) == 3


async def test_66_r_rereads_without_duplicating():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        before = rows(app)
        await pilot.press("r")
        await pilot.pause()
        assert table_of(app).row_count == 3
        assert rows(app) == before


async def test_66_an_end_appended_after_mount_shows_on_r(tmp_path):
    project(tmp_path, [start(1, 0)])
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert rows(app)[0][1:3] == ["(stale)", "-"]
        append(tmp_path / ".claude" / "thread.jsonl", finish(1, 8, duration=7.5))
        await pilot.press("r")
        await pilot.pause()
        assert table_of(app).row_count == 1
        assert rows(app)[0][1:3] == ["complete", "7.5s"]


async def test_67_q_reaches_app_action_quit(monkeypatch):
    quits = []

    async def spy(self):
        quits.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert quits == [app]


@pytest.mark.parametrize("folder", ["plain", "a[/x]b"])
async def test_68_missing_claude_dir_then_stream_appears(tmp_path, folder):
    root = tmp_path / folder
    message = f".claude directory not found: {root / '.claude'}"
    explanatory = ["-", message] + ["-"] * 8
    app = DeltaTuiApp(project_dir=root)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert rows(app) == [explanatory]
        assert isinstance(table_of(app).get_row_at(0)[1], Text)
        await pilot.press("r")
        await pilot.pause()
        assert rows(app) == [explanatory]

        project(root, [start(1, 0), finish(1, 2), start(2, 3), finish(2, 5)])
        await pilot.press("r")
        await pilot.pause()
        assert [row[:2] for row in rows(app)] == [
            ["1", "complete"],
            ["2", "complete"],
        ]


async def test_any_oserror_degrades_to_one_row(monkeypatch):
    def refuse(project_dir, thread=None, now=None):
        raise PermissionError("denied [/x]")

    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert table_of(app).row_count == 3
        monkeypatch.setattr(delta_tui.app, "load_rollup", refuse)
        await pilot.press("r")
        await pilot.pause()
        assert rows(app) == [["-", "denied [/x]"] + ["-"] * 8]


async def test_69_interrupted_window(tmp_path):
    project(
        tmp_path,
        [start(1, 0), start(2, 20), finish(2, 40)],
        [hook("tool_use", 5), hook("tool_use", 25)],
    )
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert rows(app)[0][:3] == ["1", "interrupted", "-"]


@pytest.mark.parametrize("duration", ["12.5", 10**400])
async def test_70_non_numeric_duration(tmp_path, duration):
    project(tmp_path, [start(1, 0), finish(1, 9, duration=duration)])
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert rows(app)[0][:3] == ["1", "complete", "-"]
        await pilot.press("r")
        await pilot.pause()
        assert table_of(app).row_count == 1
        assert rows(app)[0][:3] == ["1", "complete", "-"]


@pytest.mark.parametrize(
    "status, shown", [("a[/x]b", "a[/x]b"), (5, "(open)")]
)
async def test_70_end_status(tmp_path, status, shown):
    project(tmp_path, [start(1, 0), finish(1, 9, status=status)])
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(table_of(app).get_row_at(0)[1], Text)
        assert rows(app)[0][:3] == ["1", shown, "1.0s"]


def test_70_title():
    assert DeltaTuiApp.TITLE == "Delta TUI"


async def test_71_columns_and_first_fixture_row():
    app = DeltaTuiApp(project_dir=FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        labels = [column.label.plain for column in table_of(app).ordered_columns]
        assert labels == HEADERS
        assert rows(app)[0] == [
            "1",
            "complete",
            "42.5s",
            "2",
            "2",
            "0s",
            "0s",
            "-",
            "-",
            "42s",
        ]


async def test_72_open_window_without_a_clock(tmp_path, monkeypatch):
    project(
        tmp_path,
        [start(1, 0)],
        [
            phase_one(0),
            pytest_call(10),
            hook("tool_result", 40.6, tool_use_id="t1"),
            hook("stop", 100),
        ],
    )
    spy_load(monkeypatch, now=None)
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        (row,) = rows(app)
        assert row[1:3] == ["(open)", "-"]
        assert row[5:] == ["69s", "31s", "-", "-", "-"]


async def test_73_load_gets_the_current_time(monkeypatch):
    seen = spy_load(monkeypatch)
    app = DeltaTuiApp(project_dir=FIXTURE, refresh_interval=0)  # no poll tick
    before_mount = datetime.now(timezone.utc)
    async with app.run_test() as pilot:
        await pilot.pause()
        after_mount = datetime.now(timezone.utc)
        assert len(seen) == 1
        assert seen[0].utcoffset() == timedelta(0)
        assert before_mount <= seen[0] <= after_mount

        before_press = datetime.now(timezone.utc)
        await pilot.press("r")
        await pilot.pause()
        after_press = datetime.now(timezone.utc)
        assert len(seen) == 2
        assert seen[1].utcoffset() == timedelta(0)
        assert before_press <= seen[1] <= after_press


async def test_73_open_window_row_at_a_given_time(tmp_path, monkeypatch):
    project(tmp_path, [start(1, 0)], [phase_one(0), pytest_call(30)])
    spy_load(monkeypatch, now=T0 + timedelta(seconds=50.4))
    app = DeltaTuiApp(project_dir=tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert rows(app) == [
            ["1", "P1 Test", "50.4s", "1", "0", "30s", "20s", "-", "-", "0s"]
        ]


async def test_thread_selects_its_stream(tmp_path):
    project(tmp_path, [start(7, 0), finish(7, 1)], name="wanted")
    project(tmp_path, [start(8, 0), finish(8, 1)], name="other")
    app = DeltaTuiApp(project_dir=tmp_path, thread="wanted")
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [row[0] for row in rows(app)] == ["7"]


def snapshot(root):
    return {
        path.relative_to(root): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


async def test_running_the_app_changes_no_file(tmp_path):
    root = tmp_path / "run"
    shutil.copytree(FIXTURE, root)
    before = snapshot(root)
    app = DeltaTuiApp(project_dir=root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.press("q")
    assert snapshot(root) == before


# --- the command line -------------------------------------------------------


def test_parse_arguments_reads_both_flags():
    args = parse_arguments(["--project", "my_proj", "--thread", "t1"])
    assert (args.project, args.thread) == ("my_proj", "t1")


def test_parse_arguments_defaults(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["deltatui", "--thread", "from-argv"])
    args = parse_arguments([])
    assert (args.project, args.thread) == (None, None)
    assert parse_arguments().thread == "from-argv"


def test_parse_arguments_help(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit):
        parse_arguments(["--help"])
    out = capsys.readouterr().out
    assert out.startswith("usage: deltatui ")
    assert "open this project's rollup directly (default: browse)" in out
    assert "named thread stream" in out


def test_build_app_keeps_the_path_as_given():
    app = build_app(["--project", "some/../my_proj", "--thread", "t1"])
    assert isinstance(app, DeltaTuiApp)
    assert app.project_dir == Path("some/../my_proj")
    assert app.thread == "t1"


def test_main_runs_the_app_and_returns_zero(monkeypatch):
    ran = []
    monkeypatch.setattr(DeltaTuiApp, "run", lambda self: ran.append(self))
    assert not inspect.iscoroutinefunction(main)
    assert main(["--project", "my_proj"]) == 0
    assert [app.project_dir for app in ran] == [Path("my_proj")]


# --- the project browser ----------------------------------------------------


def browser(root, interval="0"):
    return build_app(["--root", str(root), "--refresh-interval", interval])


def projects_table(app):
    return app.screen.query_one("#projects", DataTable)


def listing(app):
    """The browser's rows, by project name: the order follows fixture mtimes."""
    table = projects_table(app)
    found = [cells(table, number) for number in range(table.row_count)]
    return {row[0]: row[1:] for row in found}


def names(app):
    table = projects_table(app)
    return [cells(table, number)[0] for number in range(table.row_count)]


def dated_root(tmp_path):
    """A copy of ``sample_root`` that lists ``beta`` and then ``alpha``."""
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    for name, mtime in (("alpha", 100), ("beta", 200)):
        for stream in (root / name / ".claude").glob("*.jsonl"):
            os.utime(stream, (mtime, mtime))
    return root


async def test_21_one_row_per_project():
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        assert app.screen.root == SAMPLE_ROOT
        table = projects_table(app)
        assert table.cursor_type == "row"
        assert [column.label.plain for column in table.ordered_columns] == [
            "Project",
            "Milestones",
            "Status",
        ]
        assert table.row_count == 2
        assert sorted(key.value for key in table.rows) == ["alpha", "beta"]
        assert listing(app) == {
            "alpha": ["2", "complete"],
            "beta": ["1", "(open)"],
        }
        order = [
            type(widget)
            for widget in app.screen.children
            if isinstance(widget, (Header, DataTable, Footer))
        ]
        assert order == [Header, DataTable, Footer]


async def test_21_q_on_the_browser_reaches_app_action_quit(monkeypatch):
    quits = []

    async def spy(self):
        quits.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        await pilot.press("q")
        await pilot.pause()
        assert quits == [app]


@pytest.mark.parametrize("folder", ["plain", "e[/x]e"])
@pytest.mark.parametrize(
    "exists, message", [(True, "no projects under"), (False, "cannot list")]
)
async def test_22_message_rows(tmp_path, folder, exists, message):
    root = tmp_path / folder
    if exists:
        root.mkdir(parents=True)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        for _ in range(2):  # the mount, then a reload
            table = projects_table(app)
            assert table.row_count == 1
            first = table.get_row_at(0)[0]
            assert isinstance(first, Text)
            assert str(first) == f"({message} {root})"
            assert [key.value for key in table.rows] == [None]
            await pilot.press("r")
            await pilot.pause()


async def test_23_enter_pushes_the_rollup(tmp_path):
    root = dated_root(tmp_path)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == root / "beta"
        assert app.screen.thread is None
        assert app.screen.refresh_interval == 0
        assert [row[0] for row in rows(app)] == ["1"]


@pytest.mark.parametrize("exists", [True, False])
async def test_24_enter_on_a_message_row_pushes_nothing(tmp_path, exists):
    app = browser(tmp_path if exists else tmp_path / "gone")
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert screen.focused is projects_table(app)
        depth = len(app.screen_stack)
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen is screen
        assert isinstance(app.screen, SelectionScreen)
        assert len(app.screen_stack) == depth


async def test_25_escape_returns_to_the_same_browser_and_row(tmp_path):
    app = browser(dated_root(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        selection = app.screen
        assert names(app) == ["beta", "alpha"]
        await pilot.press("down", "enter")
        await pilot.pause()
        assert app.screen.project_dir.name == "alpha"
        assert app.screen.check_action("back", ()) is True
        assert app.screen.check_action("refresh", ()) is True
        assert "escape" in app.screen.active_bindings
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is selection
        table = projects_table(app)
        assert table.cursor_coordinate == Coordinate(1, 0)
        assert names(app)[table.cursor_row] == "alpha"


async def test_25_escape_does_nothing_in_project_mode():
    app = build_app(["--project", str(FIXTURE), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, RollupScreen)
        assert not any(isinstance(s, SelectionScreen) for s in app.screen_stack)
        assert screen.check_action("back", ()) is False
        assert screen.check_action("quit", ()) is True
        assert "escape" not in screen.active_bindings
        depth = len(app.screen_stack)
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        assert len(app.screen_stack) == depth


async def test_26_status_cells_and_text_as_written(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    (root / "empty" / ".claude").mkdir(parents=True)
    project(
        root / "p[b]q",
        [start(1, 0), finish(1, 9, status="a[/x]b", duration=10**400)],
    )
    project(root / "five", [start(1, 0), finish(1, 9, status=5)])
    app = browser(root)
    expected = {
        "alpha": ["2", "complete"],
        "beta": ["1", "(open)"],
        "empty": ["0", "(none)"],
        "p[b]q": ["1", "a[/x]b"],
        "five": ["1", "(open)"],
    }
    async with app.run_test() as pilot:
        await pilot.pause()
        for _ in range(2):  # the mount, then a reload
            assert listing(app) == expected
            table = projects_table(app)
            for number in range(table.row_count):
                name, _count, status = table.get_row_at(number)
                assert isinstance(name, Text)
                assert isinstance(status, Text)
            await pilot.press("r")
            await pilot.pause()


async def test_19_unreadable_lifecycle_in_the_browser_and_rollup(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert listing(app) == {
            "alpha": ["2", "complete"],
            "beta": ["1", "(open)"],
            "gamma": ["0", "(none)"],
        }
        await pilot.press(*["down"] * names(app).index("gamma"), "enter")
        await pilot.pause()
        assert app.screen.project_dir == root / "gamma"
        (row,) = rows(app)
        assert row[0] == "-"
        assert "gamma-thread.jsonl" in row[1]


async def test_reload_keeps_the_cursor_and_clamps_it(tmp_path):
    root = dated_root(tmp_path)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "r")
        await pilot.pause()
        assert projects_table(app).cursor_coordinate == Coordinate(1, 0)
        shutil.rmtree(root / "alpha")
        await pilot.press("r")
        await pilot.pause()
        assert names(app) == ["beta"]
        assert projects_table(app).cursor_coordinate == Coordinate(0, 0)


async def test_restore_cursor_leaves_it_without_a_target_or_rows():
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = projects_table(app)
        _restore_cursor(table, Coordinate(99, 0))
        assert table.cursor_coordinate == Coordinate(1, 0)
        _restore_cursor(table, None)
        assert table.cursor_coordinate == Coordinate(1, 0)
        table.clear()
        _restore_cursor(table, Coordinate(1, 0))
        assert table.cursor_coordinate == Coordinate(0, 0)


@pytest.mark.parametrize("interval, timers", [("0", []), ("30", [30.0])])
async def test_browser_sets_one_timer_only_for_a_positive_interval(
    monkeypatch, interval, timers
):
    seen = []
    real = SelectionScreen.set_interval

    def spy(self, every, callback=None, **kwargs):
        if getattr(callback, "__name__", "") == "_load":  # not Textual's own
            seen.append(every)
        return real(self, every, callback, **kwargs)

    monkeypatch.setattr(SelectionScreen, "set_interval", spy)
    app = browser(SAMPLE_ROOT, interval)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert seen == timers


async def test_browser_reloads_on_its_interval(tmp_path):
    app = browser(tmp_path, "0.05")
    async with app.run_test() as pilot:
        await pilot.pause()
        selection = app.screen
        project(tmp_path / "late", [start(1, 0)])
        await pilot.pause(0.3)
        assert names(app) == ["late"]
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.refresh_interval == 0.05
        project(tmp_path / "later", [start(1, 0)])
        await pilot.pause(0.3)
        await pilot.press("escape")
        await pilot.pause(0.3)  # the uncovered browser polls again
        assert app.screen is selection
        assert sorted(names(app)) == ["late", "later"]


async def test_browsing_changes_no_file(tmp_path):
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    before = snapshot(root)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r", "enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.press("q")
    assert snapshot(root) == before


# --- construction and the command line: (27), (28), (29) --------------------


def test_27_refresh_interval_and_project_defaults(tmp_path):
    assert SelectionScreen(tmp_path).refresh_interval == 1.0
    assert RollupScreen(tmp_path).refresh_interval == 1.0
    assert DeltaTuiApp().refresh_interval == 1.0
    assert DeltaTuiApp().project_dir is None
    assert parse_arguments([]).refresh_interval == 1.0
    assert parse_arguments([]).root == "."


def test_28_kwargs_and_paths():
    assert DeltaTuiApp(root=Path("."), ansi_color=True).ansi_color is True
    assert build_app(["--project", "rel"]).project_dir == Path("rel")
    app = build_app(["--root", "/r"])
    assert app.root == Path("/r")
    assert isinstance(app.root, Path)
    assert app.project_dir is None
    assert build_app(["--refresh-interval", "0"]).refresh_interval == 0.0


async def test_app_without_a_root_browses_the_current_directory(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    project(tmp_path / "here", [start(1, 0)])
    app = DeltaTuiApp(refresh_interval=0)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert names(app) == ["here"]


def test_29_help(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    with pytest.raises(SystemExit):
        parse_arguments(["--help"])
    out = capsys.readouterr().out
    assert out.startswith("usage: deltatui ")
    options = " ".join(out.split("options:")[1].split())
    for flag, text in (
        ("--root ROOT", "directory of projects to browse (default: .)"),
        (
            "--project PROJECT",
            "open this project's rollup directly (default: browse)",
        ),
        ("--thread THREAD", "named thread stream"),
        (
            "--refresh-interval REFRESH_INTERVAL",
            "seconds between automatic reloads; 0 disables (default: 1.0)",
        ),
    ):
        assert f"{flag} {text}" in options


# --- the feed screen: (39)-(47) ---------------------------------------------


def feed_app(root, interval="0", *extra):
    """Project mode; ``f`` then opens the feed."""
    return build_app(
        ["--project", str(root), "--refresh-interval", interval, *extra]
    )


async def open_feed(pilot):
    await pilot.pause()
    await pilot.press("f")
    await pilot.pause()
    assert isinstance(pilot.app.screen, FeedScreen)
    return pilot.app.screen.query_one("#feed", DataTable)


async def press(pilot, *keys):
    await pilot.press(*keys)
    await pilot.pause()
    await pilot.wait_for_scheduled_animations()
    await pilot.pause()


def feed_rows(table):
    return [cells(table, number) for number in range(table.row_count)]


def sample_copy(tmp_path, name="run"):
    root = tmp_path / name
    shutil.copytree(FIXTURE, root)
    return root


def sample_events():
    return delta_tui.load_feed(FIXTURE)


async def test_39_one_row_per_event_and_r_appends_nothing():
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        assert table.row_count == len(sample_events())
        assert [column.label.plain for column in table.ordered_columns] == [
            "Time",
            "M#",
            "Event",
        ]
        assert feed_rows(table)[0] == ["10:00:00", "M1", "▶ START"]
        order = [
            type(widget)
            for widget in app.screen.children
            if isinstance(widget, (Header, DataTable, Footer))
        ]
        assert order == [Header, DataTable, Footer]
        before = feed_rows(table)
        await press(pilot, "r")
        assert feed_rows(table) == before


async def test_39_q_and_escape_on_the_feed(monkeypatch):
    quits = []

    async def spy(self):
        quits.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        await press(pilot, "q")
        assert quits == [app]
        await press(pilot, "escape")
        assert isinstance(app.screen, RollupScreen)


def test_39_bindings_and_default_interval(tmp_path):
    assert [binding[0] for binding in RollupScreen.BINDINGS] == [
        "r", "q", "f", "escape",
    ]
    assert [binding[0] for binding in FeedScreen.BINDINGS] == ["r", "q", "escape"]
    assert FeedScreen(tmp_path).refresh_interval == 1.0


async def test_39_f_opens_the_named_threads_feed(tmp_path):
    project(tmp_path, [start(1, 0)], name="one")
    project(tmp_path, [start(7, 0)], name="two")
    os.utime(tmp_path / ".claude" / "one.jsonl", (100, 100))
    os.utime(tmp_path / ".claude" / "two.jsonl", (200, 200))
    app = feed_app(tmp_path, "0", "--thread", "one")
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        assert feed_rows(table)[0][1] == "M1"


async def test_40_event_cells(tmp_path):
    prompted = [
        hook(
            "user_prompt_submit",
            number,
            prompt=f"This invocation is Phase {number} (x).",
        )
        for number in (1, 2, 3)
    ]
    project(
        tmp_path,
        [start(1, 0), finish(1, 30, status="a[/x]b")],
        [
            *prompted,
            hook("stop", 4),
            hook("tool_use", 5, tool_name="a[/x]b"),
            hook(
                "tool_use",
                6,
                tool_name="Bash",
                tool_use_id="w",
                writes=["/b/tests/test_x.py", "/b/conftest.py"],
            ),
            hook("tool_result", 7, tool_use_id="w"),
            hook(
                "tool_use",
                8,
                tool_name="Bash",
                tool_use_id="id",
                writes=["/b/app/[id].tsx"],
            ),
            hook("tool_result", 9, tool_use_id="id", is_error=True, tool_name="Bash"),
            hook("tool_use", 40, tool_name="Read"),
        ],
    )
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        assert [row[2] for row in feed_rows(table)] == [
            "▶ START",
            "↓ Phase 1 · Implement",
            "↓ Phase 2 · Retrospective",
            "↓ Phase 3",
            "stop",
            "· a[/x]b",
            "· Bash",
            "✎ test_x.py, conftest.py",
            "· Bash",
            "✗ Bash",
            "✎ [id].tsx",
            "◼ END (a[/x]b)",
            "· Read",
        ]
        assert feed_rows(table)[-1][:2] == ["10:00:40", "-"]
        for number in range(table.row_count):
            assert isinstance(table.get_row_at(number)[2], Text)


async def test_41_a_shrunk_stream_appends_nothing_twice(tmp_path):
    root = sample_copy(tmp_path)
    log = root / ".claude" / "claude_code_events.jsonl"
    original = log.read_text()
    app = feed_app(root)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        before = feed_rows(table)
        log.write_text("")
        await press(pilot, "r")
        assert feed_rows(table) == before
        log.write_text(original)
        await press(pilot, "r")
        assert feed_rows(table) == before
        append(log, {"type": "tool_use", "timestamp": "2026-08-29T11:00:00Z"})
        await press(pilot, "r")
        assert table.row_count == len(before) + 1


def test_42_no_screen_is_exported():
    for name in ("RollupScreen", "SelectionScreen", "FeedScreen"):
        assert name not in delta_tui.__all__


def numbered(first, last):
    return [hook("tool_use", number) for number in range(first, last)]


async def test_43_follows_the_bottom_only_from_the_bottom(tmp_path):
    project(tmp_path, [start(1, 0)], numbered(1, 61))
    log = tmp_path / ".claude" / "claude_code_events.jsonl"
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        assert table.scroll_y == table.max_scroll_y > 0

        previous = table.max_scroll_y
        append(log, *numbered(61, 66))
        await press(pilot, "r")
        assert table.scroll_y == table.max_scroll_y > previous

        await press(pilot, "up")
        held = table.scroll_y
        assert held < table.max_scroll_y
        append(log, *numbered(66, 71))
        await press(pilot, "r")
        assert table.scroll_y == held

        await press(pilot, "ctrl+end")
        previous = table.max_scroll_y
        append(log, *numbered(71, 76))
        await press(pilot, "r")
        assert table.scroll_y == table.max_scroll_y > previous

        previous = table.max_scroll_y
        (tmp_path / ".claude").rename(tmp_path / "away")
        await press(pilot, "r")
        assert table.scroll_y == table.max_scroll_y > previous


@pytest.mark.parametrize("folder", ["plain", "a[/x]b"])
async def test_44_one_row_while_there_is_no_claude_dir(tmp_path, folder):
    root = tmp_path / folder
    app = feed_app(root)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        expected = [["-", "-", f".claude directory not found: {root / '.claude'}"]]
        assert feed_rows(table) == expected
        await press(pilot, "r")
        await press(pilot, "r")
        assert feed_rows(table) == expected
        assert isinstance(table.get_row_at(0)[2], Text)


async def test_45_the_stream_appears_after_the_error_row(tmp_path):
    root = tmp_path / "late"
    app = feed_app(root)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        shutil.copytree(FIXTURE / ".claude", root / ".claude")
        await press(pilot, "r")
        assert table.row_count == 1 + len(sample_events())


async def test_46_fail_succeed_fail_twice(tmp_path):
    root = tmp_path / "late"
    app = feed_app(root)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        shutil.copytree(FIXTURE / ".claude", root / ".claude")
        await press(pilot, "r")
        (root / ".claude").rename(root / "away")
        await press(pilot, "r")
        await press(pilot, "r")
        assert table.row_count == 1 + len(sample_events()) + 1


async def test_47_unreadable_lifecycle_is_one_row(tmp_path):
    (tmp_path / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    app = feed_app(tmp_path)
    async with app.run_test() as pilot:
        table = await open_feed(pilot)
        ((time, milestone, message),) = feed_rows(table)
        assert (time, milestone) == ("-", "-")
        assert "gamma-thread.jsonl" in message


# --- auto-refresh and cursors: (48)-(52) ------------------------------------


SCREENS = (SelectionScreen, RollupScreen, FeedScreen)


def spy_intervals(monkeypatch):
    """Record ``(screen class name, interval)`` for each ``_load`` timer."""
    seen = []
    for cls in SCREENS:
        original = cls.set_interval

        def spy(self, every, callback=None, _original=original, **kwargs):
            if getattr(callback, "__name__", "") == "_load":
                seen.append((type(self).__name__, every))
            return _original(self, every, callback, **kwargs)

        monkeypatch.setattr(cls, "set_interval", spy)
    return seen


def count_calls(monkeypatch, name):
    """Count the app's calls of the loader ``name``."""
    calls = []
    original = getattr(delta_tui.app, name)

    def spy(*args, **kwargs):
        calls.append(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(delta_tui.app, name, spy)
    return calls


async def test_48_zero_interval_sets_no_timer_in_browser_mode(
    tmp_path, monkeypatch
):
    seen = spy_intervals(monkeypatch)
    root = dated_root(tmp_path)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await press(pilot, "enter")
        table = await open_feed(pilot)
        before = table.row_count
        append(
            root / "beta" / ".claude" / "claude_code_events.jsonl",
            {"type": "tool_use", "timestamp": "2027-01-01T00:00:00Z"},
        )
        await press(pilot, "r")
        assert table.row_count == before + 1
        assert seen == []


async def test_48_zero_interval_sets_no_timer_in_project_mode(monkeypatch):
    seen = spy_intervals(monkeypatch)
    loads = count_calls(monkeypatch, "load_rollup")
    app = feed_app(FIXTURE)
    async with app.run_test() as pilot:
        await pilot.pause()
        await press(pilot, "r")
        assert len(loads) == 2
        await open_feed(pilot)
        assert seen == []


async def test_49_each_screen_wires_one_timer(monkeypatch):
    seen = spy_intervals(monkeypatch)
    app = browser(SAMPLE_ROOT, "30")
    async with app.run_test() as pilot:
        await pilot.pause()
        await press(pilot, "enter")
        await open_feed(pilot)
        await press(pilot, "escape")
        await press(pilot, "escape")
        assert seen == [
            ("SelectionScreen", 30.0),
            ("RollupScreen", 30.0),
            ("FeedScreen", 30.0),
        ]


async def covered_screen_rests(pilot, calls, key):
    """Push with ``key``; ``calls`` stop, and start again after ``escape``."""
    count = len(calls)
    await pilot.pause(0.3)
    assert len(calls) > count  # it was polling
    await pilot.press(key)
    await pilot.pause()
    count = len(calls)
    await pilot.pause(0.3)
    assert len(calls) == count
    await pilot.press("escape")
    await pilot.pause(0.3)
    assert len(calls) > count


async def test_49_covered_browser_reads_nothing(monkeypatch):
    calls = count_calls(monkeypatch, "list_projects")
    app = browser(SAMPLE_ROOT, "0.05")
    async with app.run_test() as pilot:
        await pilot.pause()
        await covered_screen_rests(pilot, calls, "enter")


async def test_49_covered_rollup_reads_nothing_while_the_feed_polls(monkeypatch):
    rollups = count_calls(monkeypatch, "load_rollup")
    feeds = count_calls(monkeypatch, "load_feed")
    app = feed_app(FIXTURE, "0.05")
    async with app.run_test() as pilot:
        await pilot.pause()
        await covered_screen_rests(pilot, rollups, "f")
        assert len(feeds) > 1  # the feed polled while it was on top


@pytest.mark.parametrize("keys", [(), ("f",)])
async def test_50_polling_a_project_changes_no_file(tmp_path, monkeypatch, keys):
    loads = count_calls(monkeypatch, "load_feed" if keys else "load_rollup")
    root = sample_copy(tmp_path)
    before = dated_snapshot(root)
    app = feed_app(root, "0.05")
    async with app.run_test() as pilot:
        await pilot.pause()
        if keys:
            await pilot.press(*keys)
        await pilot.pause(0.3)
        await pilot.press("r")
        await pilot.pause()
    assert len(loads) > 2
    assert dated_snapshot(root) == before


async def test_50_polling_the_browser_changes_no_file(tmp_path, monkeypatch):
    loads = count_calls(monkeypatch, "list_projects")
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    before = dated_snapshot(root)
    app = browser(root, "0.05")
    async with app.run_test() as pilot:
        await pilot.pause(0.3)
        await pilot.press("r")
        await pilot.pause()
    assert len(loads) > 2
    assert dated_snapshot(root) == before


def dated_snapshot(root):
    return {
        path.relative_to(root): (
            path.read_bytes() if path.is_file() else None,
            path.stat().st_mtime_ns,
        )
        for path in [root, *root.rglob("*")]
    }


def test_51_no_filesystem_watch_dependency():
    package = Path(delta_tui.__file__).parent
    for name in ("app.py", "data.py"):
        source = (package / name).read_text(encoding="utf-8").lower()
        assert "watchdog" not in source
        assert "inotify" not in source


async def test_52_only_the_browser_shows_a_cursor(tmp_path):
    app = browser(dated_root(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        selection = app.screen
        table = projects_table(app)
        assert table.cursor_type == "row"
        await press(pilot, "down")
        selection._load()
        assert table.cursor_coordinate == Coordinate(1, 0)
        await press(pilot, "enter")
        assert table_of(app).cursor_type == "none"
        assert (await open_feed(pilot)).cursor_type == "none"
