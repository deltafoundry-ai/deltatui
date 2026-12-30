"""Headless tests of the rollup app."""

import inspect
import json
import os
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from rich.text import Text
from textual.app import App
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header

import delta_tui.app
from delta_tui.app import (
    DeltaTuiApp,
    FeedScreen,
    RollupScreen,
    SelectionScreen,
    build_app,
    main,
    parse_arguments,
)
from delta_tui.data import load_feed, load_rollup

SAMPLE_RUN = Path(__file__).parent / "fixtures" / "sample_run"
T0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
COLUMNS = [
    "M#",
    "Status",
    "Duration",
    "Tools",
    "Errors",
    "Decl",
    "P1 LLM",
    "P1 Test",
    "P2 LLM",
    "P2 Test",
    "Other",
]
STATUS, DURATION, DECL, P1_LLM, OTHER = 1, 2, 5, 6, 10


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
    return {"type": kind, "timestamp": at(seconds), "session_id": session, **extra}


def prompt(seconds, phase=1, session="a"):
    text = f"This invocation is Phase {phase}"
    return rec("user_prompt_submit", seconds, session, prompt=text)


def pytest_use(seconds, call_id="t1", session="a"):
    return rec(
        "tool_use",
        seconds,
        session,
        tool_name="Bash",
        tool_use_id=call_id,
        tool_input={"command": ".venv/bin/pytest -q"},
    )


def milestones(count):
    """A lifecycle of `count` complete milestones."""
    records = []
    for index in range(1, count + 1):
        records.append(start(index * 100, index))
        records.append(end(index * 100 + 50, index, duration=50.0))
    return records


def write_lines(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def make_project(root, lifecycle, events=()):
    write_lines(root / ".claude" / "thread.jsonl", lifecycle)
    write_lines(root / ".claude" / "claude_code_events.jsonl", events)
    return root


# -- screen helpers ------------------------------------------------------------


def rollup_table(app):
    return app.screen.query_one("#rollup", DataTable)


def plain_rows(app):
    table = rollup_table(app)
    return [
        [cell.plain if isinstance(cell, Text) else cell for cell in table.get_row_at(i)]
        for i in range(table.row_count)
    ]


async def refresh(pilot):
    await pilot.press("r")
    await pilot.pause()


async def settle(pilot, table):
    """Wait for a scroll animation to reach its target."""
    await pilot.pause()
    while table.scroll_y != table.scroll_target_y or table.scroll_x != table.scroll_target_x:
        await pilot.pause(0.05)


def use_load(monkeypatch, now):
    """Have the app's loads read at `now`, whatever clock it passes."""
    monkeypatch.setattr(
        delta_tui.app,
        "load_rollup",
        lambda project_dir, thread=None, **_: load_rollup(project_dir, thread, now),
    )


# -- composition and columns ---------------------------------------------------


async def test_mount_shows_one_row_per_fixture_window():
    app = DeltaTuiApp(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        table = rollup_table(app)
        assert table.row_count == len(load_rollup(SAMPLE_RUN)) == 3
        assert table.cursor_type == "none"
        widgets = [
            type(child)
            for child in app.screen.children
            if isinstance(child, (Header, DataTable, Footer))
        ]
        assert widgets == [Header, DataTable, Footer]


async def test_columns_and_fixture_cells():
    app = DeltaTuiApp(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = rollup_table(app)
        assert [column.label.plain for column in table.ordered_columns] == COLUMNS
        rows = plain_rows(app)
        assert rows[0] == [
            "1", "complete", "42.5s", "2", "2", "3", "0s", "0s", "-", "-", "42s",
        ]
        assert [row[DECL] for row in rows] == ["3", "0", "-"]
        assert isinstance(table.get_row_at(0)[STATUS], Text)


def test_title():
    assert DeltaTuiApp.TITLE == "Delta TUI"


def test_app_passes_keywords_to_textual():
    app = DeltaTuiApp(SAMPLE_RUN, "sample-thread", ansi_color=True)
    assert app.ansi_color is True
    assert app.project_dir == SAMPLE_RUN
    assert app.thread == "sample-thread"


# -- refresh and quit ----------------------------------------------------------


async def test_refresh_is_idempotent():
    app = DeltaTuiApp(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        before = plain_rows(app)
        await refresh(pilot)
        assert plain_rows(app) == before
        assert rollup_table(app).row_count == 3


async def test_refresh_shows_an_appended_end(tmp_path):
    project = make_project(tmp_path, [start(0)])
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert plain_rows(app)[0][STATUS] != "complete"
        write_lines(
            project / ".claude" / "thread.jsonl", [start(0), end(12, duration=12.0)]
        )
        await refresh(pilot)
        [row] = plain_rows(app)
        assert (row[STATUS], row[DURATION]) == ("complete", "12.0s")


async def test_refresh_follows_the_retrospective(tmp_path):
    project = make_project(tmp_path, [start(0), end(10, duration=10.0)])
    retrospective = project / ".ai" / "RETROSPECTIVE.md"
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert plain_rows(app)[0][DECL] == "-"

        retrospective.parent.mkdir()
        entry = "## Milestone 1 - One\n\n### Summary\nDone.\n"
        retrospective.write_text(entry, encoding="utf-8")
        await refresh(pilot)
        assert plain_rows(app)[0][DECL] == "?"

        entry += "\n### Assumptions & Spec Gaps (REQUIRED)\n\n-   **What I did:** It.\n"
        retrospective.write_text(entry, encoding="utf-8")
        await refresh(pilot)
        assert plain_rows(app)[0][DECL] == "1"


async def test_q_reaches_app_quit(monkeypatch):
    quits = []

    async def spy(self):
        quits.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = DeltaTuiApp(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert quits == [app]


async def test_running_the_app_changes_no_file(tmp_path):
    project = tmp_path / "run"
    shutil.copytree(SAMPLE_RUN, project)

    def snapshot():
        return {
            path.relative_to(project): path.read_bytes() if path.is_file() else None
            for path in project.rglob("*")
        }

    before = snapshot()
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        await refresh(pilot)
        await pilot.press("q")
    assert snapshot() == before


# -- degradation and markup ----------------------------------------------------


async def test_missing_claude_dir_degrades_then_recovers(tmp_path):
    project = tmp_path / "a[/x]b"
    app = DeltaTuiApp(project)
    async with app.run_test(size=(200, 24)) as pilot:
        await pilot.pause()
        message = f".claude directory not found: {project / '.claude'}"
        assert "[/x]" in message
        assert plain_rows(app) == [["-", message, *["-"] * 9]]
        assert isinstance(rollup_table(app).get_row_at(0)[STATUS], Text)

        await refresh(pilot)
        assert plain_rows(app) == [["-", message, *["-"] * 9]]

        make_project(project, milestones(2))
        await refresh(pilot)
        assert [row[0] for row in plain_rows(app)] == ["1", "2"]
        assert message not in [row[STATUS] for row in plain_rows(app)]


async def test_unreadable_stream_degrades(tmp_path):
    stream = tmp_path / ".claude" / "thread.jsonl"
    stream.mkdir(parents=True)  # opening a directory raises an OSError
    app = DeltaTuiApp(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        [row] = plain_rows(app)
        assert "thread.jsonl" in row[STATUS]
        assert row[:1] + row[2:] == ["-"] * 10
        stream.rmdir()
        write_lines(stream, milestones(1))
        await refresh(pilot)
        assert plain_rows(app)[0][STATUS] == "complete"


async def test_missing_named_thread_degrades(tmp_path):
    project = make_project(tmp_path, milestones(1))
    app = DeltaTuiApp(project, thread="absent[/x]")
    async with app.run_test() as pilot:
        await pilot.pause()
        [row] = plain_rows(app)
        missing = project / ".claude" / "absent[/x].jsonl"
        assert row[STATUS] == f"Lifecycle file not found: {missing}"


async def test_interrupted_window_row(tmp_path):
    project = make_project(
        tmp_path,
        [start(0, 1), start(20, 2), end(40, 2, duration=20.0)],
        [rec("tool_use", 10, tool_name="Read"), rec("tool_use", 30, tool_name="Read")],
    )
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        row = plain_rows(app)[0]
        assert (row[STATUS], row[DURATION]) == ("interrupted", "-")


@pytest.mark.parametrize("duration", ["12.5", 10**400], ids=["string", "huge"])
async def test_non_float_duration_renders_a_dash(tmp_path, duration):
    project = make_project(tmp_path, [start(0), end(12, duration=duration)])
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert plain_rows(app)[0][DURATION] == "-"
        await refresh(pilot)
        [row] = plain_rows(app)
        assert (row[STATUS], row[DURATION]) == ("complete", "-")


@pytest.mark.parametrize(("status", "shown"), [("a[/x]b", "a[/x]b"), (5, "(open)")])
async def test_odd_status_renders(tmp_path, status, shown):
    project = make_project(tmp_path, [start(0), end(12, status=status, duration=12.0)])
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        [row] = plain_rows(app)
        assert (row[0], row[STATUS], row[DURATION]) == ("1", shown, "12.0s")


# -- open windows and the clock ------------------------------------------------


async def test_open_window_without_a_clock(tmp_path, monkeypatch):
    project = make_project(
        tmp_path,
        [start(0)],
        [
            prompt(0),
            pytest_use(10),
            rec("tool_result", 40.6, tool_use_id="t1"),
            rec("stop", 100),
        ],
    )
    use_load(monkeypatch, None)
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        [row] = plain_rows(app)
        assert row[STATUS] == "(open)"
        assert row[DURATION] == "-"
        assert row[P1_LLM : OTHER + 1] == ["69s", "31s", "-", "-", "-"]


async def test_overlapping_phases_give_negative_other(tmp_path):
    project = make_project(
        tmp_path,
        [start(0), end(90, duration=90.0)],
        [
            prompt(0, 1, "a"),
            prompt(40, 2, "b"),
            rec("stop", 60, "a"),
            rec("stop", 90, "b"),
        ],
    )
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert plain_rows(app)[0][OTHER] == "-20s"


async def test_live_open_row(tmp_path, monkeypatch):
    project = make_project(tmp_path, [start(0)], [prompt(0), pytest_use(30)])
    use_load(monkeypatch, T0 + timedelta(seconds=50.4))
    app = DeltaTuiApp(project)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert plain_rows(app) == [
            ["1", "P1 Test", "50.4s", "1", "0", "-", "30s", "20s", "-", "-", "0s"]
        ]


async def test_each_load_passes_the_current_time(monkeypatch):
    seen = []

    def spy(project_dir, thread=None, now=None):
        seen.append((project_dir, thread, now))
        return load_rollup(project_dir, thread, now)

    monkeypatch.setattr(delta_tui.app, "load_rollup", spy)
    app = DeltaTuiApp(SAMPLE_RUN, "sample-thread")
    before = datetime.now(timezone.utc)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert before <= seen[0][2] <= datetime.now(timezone.utc)
        pressed = datetime.now(timezone.utc)
        await refresh(pilot)
        assert pressed <= seen[-1][2] <= datetime.now(timezone.utc)
        assert seen[-1][:2] == (SAMPLE_RUN, "sample-thread")


# -- scroll position -----------------------------------------------------------


async def test_refresh_keeps_the_scroll_position(tmp_path):
    project = make_project(tmp_path, milestones(49))
    stream = project / ".claude" / "thread.jsonl"
    app = DeltaTuiApp(project)
    async with app.run_test(size=(60, 24)) as pilot:
        await pilot.pause()
        table = rollup_table(app)
        await pilot.press("pagedown", "right", "right", "right")
        await settle(pilot, table)
        x, y = table.scroll_x, table.scroll_y
        assert x > 0 and y > 0

        await refresh(pilot)
        assert (table.scroll_x, table.scroll_y) == (x, y)

        write_lines(stream, milestones(50))
        await refresh(pilot)
        assert table.row_count == 50
        assert (table.scroll_x, table.scroll_y) == (x, y)

        write_lines(stream, milestones(30))
        await refresh(pilot)
        assert table.row_count == 30
        assert 0 < table.max_scroll_y < y
        assert table.scroll_y == table.max_scroll_y
        assert table.scroll_x == x


async def test_load_during_an_animated_scroll(tmp_path):
    project = make_project(tmp_path, milestones(49))
    app = DeltaTuiApp(project)
    async with app.run_test(size=(60, 24)) as pilot:
        await pilot.pause()
        table = rollup_table(app)
        table.scroll_to(y=20, duration=5, immediate=True)
        assert table.scroll_y < 20
        app.screen._load()
        await pilot.pause()
        assert table.scroll_y == 20


# -- command line and entry point ----------------------------------------------


def test_parse_arguments_reads_the_command_line_only_without_argv(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["deltatui", "--thread", "q"])
    assert parse_arguments().thread == "q"
    assert parse_arguments(None).thread == "q"
    assert parse_arguments([]).thread is None


def test_parse_arguments_values():
    defaults = parse_arguments([])
    assert (defaults.project, defaults.thread) == (None, None)
    given = parse_arguments(["--project", "some/where", "--thread", "named"])
    assert (given.project, given.thread) == ("some/where", "named")


def test_parse_arguments_help(capsys):
    with pytest.raises(SystemExit):
        parse_arguments(["--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert help_text.startswith("usage: deltatui ")
    assert "open this project's rollup directly (default: browse)" in help_text
    assert "named thread stream" in help_text


def test_build_app():
    app = build_app(["--project", "some/where", "--thread", "named"])
    assert isinstance(app, DeltaTuiApp)
    assert app.project_dir == Path("some/where")
    assert app.thread == "named"


def test_main_runs_the_app_and_returns_zero(monkeypatch):
    ran = []
    monkeypatch.setattr(DeltaTuiApp, "run", lambda self: ran.append(self.project_dir))
    assert not inspect.iscoroutinefunction(main)
    assert main(["--project", "some/where"]) == 0
    assert ran == [Path("some/where")]


# -- the project browser -------------------------------------------------------

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


def browser(root, interval="0"):
    return build_app(["--root", str(root), "--refresh-interval", interval])


def projects_table(app):
    return app.screen.query_one("#projects", DataTable)


def project_rows(app):
    table = projects_table(app)
    return [
        [cell.plain if isinstance(cell, Text) else cell for cell in table.get_row_at(i)]
        for i in range(table.row_count)
    ]


def project_names(app):
    return [row[0] for row in project_rows(app)]


def date_project(root, name, mtime):
    for path in (root / name / ".claude").glob("*.jsonl"):
        os.utime(path, (mtime, mtime))


def numbered_root(root, count=45):
    """Projects `p00`.., dated so that they list in that order."""
    for number in range(count):
        make_project(root / f"p{number:02}", milestones(1))
        date_project(root, f"p{number:02}", 2_000_000 - number)
    return root


def three_projects(tmp_path):
    root = Path(shutil.copytree(SAMPLE_ROOT, tmp_path / "root"))
    shutil.copytree(root / "alpha", root / "gamma")
    for age, name in enumerate(("alpha", "beta", "gamma")):
        date_project(root, name, 2_000_000 - age)
    return root


async def test_browser_composition_and_rows():
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        table = projects_table(app)
        assert table.cursor_type == "row"
        assert [column.label.plain for column in table.ordered_columns] == [
            "Project", "Milestones", "Status",
        ]
        assert sorted(project_names(app)) == ["alpha", "beta"]
        widgets = [
            type(child)
            for child in app.screen.children
            if isinstance(child, (Header, DataTable, Footer))
        ]
        assert widgets == [Header, DataTable, Footer]


async def test_q_on_the_browser_reaches_app_quit(monkeypatch):
    quits = []

    async def spy(self):
        quits.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        assert quits == [app]


@pytest.mark.parametrize("parts", [(), ("e[", "x]e")], ids=["plain", "markup"])
async def test_empty_and_missing_roots_explain_themselves(tmp_path, parts):
    empty = tmp_path.joinpath(*parts)
    empty.mkdir(parents=True, exist_ok=True)
    missing = empty / "absent"
    for root, message in (
        (empty, f"(no projects under {empty})"),
        (missing, f"(cannot list {missing})"),
    ):
        app = browser(root)
        async with app.run_test(size=(200, 24)) as pilot:
            await pilot.pause()
            table = projects_table(app)
            assert table.row_count == 1
            cell = table.get_row_at(0)[0]
            assert isinstance(cell, Text)
            assert str(cell) == message
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, SelectionScreen)


async def test_enter_drills_in_and_escape_returns_to_the_same_row(tmp_path):
    app = browser(three_projects(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        selection = app.screen
        await pilot.press("down", "enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == selection.root / "beta"
        assert app.screen.refresh_interval == 0
        assert app.screen.check_action("back", ()) is True
        assert "escape" in app.screen.active_bindings
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is selection
        assert projects_table(app).cursor_row == 1


async def test_escape_does_nothing_in_project_mode():
    app = build_app(["--project", str(SAMPLE_RUN), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert screen.refresh_interval == 0
        assert screen.check_action("back", ()) is False
        assert screen.check_action("refresh", ()) is True
        assert "escape" not in screen.active_bindings
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen


@pytest.mark.parametrize(
    ("change", "names", "row"),
    [
        (3_000_000, ["beta", "alpha", "gamma"], 0),
        (1_000_000, ["alpha", "gamma", "beta"], 2),
        (None, ["alpha", "gamma"], 1),
    ],
    ids=["newest", "oldest", "removed"],
)
async def test_the_cursor_follows_its_project(tmp_path, change, names, row):
    root = three_projects(tmp_path)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")
        assert project_names(app) == ["alpha", "beta", "gamma"]
        if change is None:
            shutil.rmtree(root / "beta")
        else:
            date_project(root, "beta", change)
        await refresh(pilot)
        assert project_names(app) == names
        assert projects_table(app).cursor_row == row


async def test_status_cells_and_markup_in_names(tmp_path):
    root = Path(shutil.copytree(SAMPLE_ROOT, tmp_path / "root"))
    (root / "none" / ".claude").mkdir(parents=True)
    make_project(root / "p[b]q", [start(0), end(12, status="a[/x]b", duration=10**400)])
    make_project(root / "five", [start(0), end(12, status=5)])
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        for _ in range(2):
            rows = {row[0]: row[1:] for row in project_rows(app)}
            assert rows == {
                "alpha": ["2", "complete"],
                "beta": ["1", "(open)"],
                "none": ["0", "(none)"],
                "p[b]q": ["1", "a[/x]b"],
                "five": ["1", "(open)"],
            }
            table = projects_table(app)
            for position in range(table.row_count):
                name, _count, status = table.get_row_at(position)
                assert isinstance(name, Text) and isinstance(status, Text)
            await refresh(pilot)


async def test_unreadable_project_in_the_browser_and_its_rollup(tmp_path):
    root = Path(shutil.copytree(SAMPLE_ROOT, tmp_path / "root"))
    (root / "gamma" / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        rows = {row[0]: row[1:] for row in project_rows(app)}
        assert rows["gamma"] == ["0", "(none)"]
        assert len(rows) == 3
        # It has no stream file, so it lists last.
        await pilot.press("down", "down", "enter")
        await pilot.pause()
        assert app.screen.project_dir == root / "gamma"
        assert len(plain_rows(app)) == 1


def test_refresh_interval_and_project_defaults(tmp_path):
    assert SelectionScreen(tmp_path).refresh_interval == 1.0
    assert RollupScreen(tmp_path).refresh_interval == 1.0
    app = DeltaTuiApp()
    assert app.refresh_interval == 1.0
    assert app.project_dir is None


def test_build_app_keeps_paths_and_keywords():
    assert DeltaTuiApp(root=Path("."), ansi_color=True).ansi_color is True
    assert build_app(["--project", "rel"]).project_dir == Path("rel")
    assert build_app(["--project", "some/../p"]).project_dir == Path("some/../p")
    app = build_app(["--root", "/r", "--refresh-interval", "2.5"])
    assert app.root == Path("/r")
    assert (app.project_dir, app.refresh_interval) == (None, 2.5)
    assert build_app([]).root == Path(".")


def test_help_lists_all_four_flags(capsys):
    with pytest.raises(SystemExit):
        parse_arguments(["--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert help_text.startswith("usage: deltatui ")
    for expected in (
        "--project PROJECT open this project's rollup directly (default: browse)",
        "--thread THREAD named thread stream",
        "--root ROOT directory of projects to browse (default: .)",
        "--refresh-interval REFRESH_INTERVAL seconds between automatic reloads; "
        "0 disables (default: 1.0)",
    ):
        assert expected in help_text


async def test_the_active_browser_polls(tmp_path):
    app = browser(tmp_path, interval="0.05")
    async with app.run_test() as pilot:
        await pilot.pause()
        make_project(tmp_path / "late", milestones(1))
        await pilot.pause(0.3)
        assert project_names(app) == ["late"]


async def test_a_zero_interval_does_not_poll(tmp_path):
    app = browser(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        make_project(tmp_path / "late", milestones(1))
        await pilot.pause(0.3)
        assert project_names(app) != ["late"]


async def test_running_the_browser_changes_no_file(tmp_path):
    root = three_projects(tmp_path)

    def snapshot():
        return {
            path: path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")
        }

    before = snapshot()
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await refresh(pilot)
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("escape", "q")
    assert snapshot() == before


async def test_browser_keeps_its_place_across_reloads(tmp_path):
    root = numbered_root(tmp_path)
    app = browser(root)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        table = projects_table(app)
        await pilot.press(*["down"] * 30)
        await pilot.press(*["up"] * 8)
        await settle(pilot, table)
        y = table.scroll_y
        assert table.cursor_row == 22 and y > 0

        await refresh(pilot)
        await settle(pilot, table)
        assert (table.cursor_row, table.scroll_y) == (22, y)

        date_project(root, "p22", 1_000_000)
        await refresh(pilot)
        await settle(pilot, table)
        assert table.cursor_row == 44
        assert table.scroll_y == table.max_scroll_y

        date_project(root, "p22", 2_000_000 - 22)
        await refresh(pilot)
        table.scroll_to(y=0, animate=False)
        await settle(pilot, table)
        await refresh(pilot)
        await settle(pilot, table)
        assert (table.cursor_row, table.scroll_y) == (22, 0)

        date_project(root, "p22", 1_000_000)
        await refresh(pilot)
        await settle(pilot, table)
        assert (table.cursor_row, table.scroll_y) == (44, 0)


@pytest.mark.parametrize(
    ("count", "downs"), [(3, 2), (45, 44)], ids=["short", "at-the-bottom"]
)
async def test_a_growing_list_keeps_the_cursor_in_view(tmp_path, count, downs):
    root = numbered_root(tmp_path, count)
    app = browser(root)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        table = projects_table(app)
        await pilot.press(*["down"] * downs)
        await settle(pilot, table)
        # Forty newer projects push the cursor's own far down the list.
        for number in range(40):
            make_project(root / f"new{number:02}", milestones(1))
            date_project(root, f"new{number:02}", 3_000_000)
        await refresh(pilot)
        await settle(pilot, table)
        assert table.cursor_row == downs + 40
        # 21 rows are in view; the view moved only as far as it had to.
        assert table.scroll_y == downs + 40 - 20


# -- the feed screen ------------------------------------------------------------


@pytest.fixture
def kolkata(monkeypatch):
    """Fix local time, so that a `Time` cell does not depend on the host's zone."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def project_app(project, interval="0", *flags):
    return build_app(
        ["--project", str(project), "--refresh-interval", interval, *flags]
    )


def feed_table(app):
    return app.screen.query_one("#feed", DataTable)


def feed_rows(app):
    table = feed_table(app)
    return [
        [cell.plain if isinstance(cell, Text) else cell for cell in table.get_row_at(i)]
        for i in range(table.row_count)
    ]


async def open_feed(pilot):
    await pilot.pause()
    await pilot.press("f")
    await pilot.pause()
    assert isinstance(pilot.app.screen, FeedScreen)


def write_events(project, events):
    write_lines(project / ".claude" / "claude_code_events.jsonl", events)


def reads(count):
    """`count` tool calls, one a second."""
    return [rec("tool_use", n, tool_name="Read") for n in range(count)]


async def test_feed_mounts_one_row_per_event_and_refresh_adds_none(kolkata):
    app = project_app(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        events = load_feed(SAMPLE_RUN)
        table = feed_table(app)
        assert table.row_count == len(events) > 0
        assert table.cursor_type == "none"
        assert [column.label.plain for column in table.ordered_columns] == [
            "Time", "M#", "Event",
        ]
        widgets = [
            type(child)
            for child in app.screen.children
            if isinstance(child, (Header, DataTable, Footer))
        ]
        assert widgets == [Header, DataTable, Footer]
        assert feed_rows(app)[0] == ["15:30:00", "M1", "▶ START"]
        assert all(isinstance(table.get_row_at(i)[2], Text) for i in range(len(events)))
        before = feed_rows(app)
        await refresh(pilot)
        assert feed_rows(app) == before


async def test_escape_returns_from_the_feed_to_the_rollup():
    app = project_app(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await pilot.pause()
        rollup = app.screen
        await open_feed(pilot)
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is rollup


async def test_q_on_the_feed_reaches_app_quit(monkeypatch):
    quits = []

    async def spy(self):
        quits.append(self)

    monkeypatch.setattr(App, "action_quit", spy)
    app = project_app(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        await pilot.press("q")
        await pilot.pause()
        assert quits == [app]


def test_binding_order_and_feed_defaults(tmp_path):
    assert [b[0] for b in RollupScreen.BINDINGS] == ["r", "q", "f", "escape"]
    assert [b[0] for b in FeedScreen.BINDINGS] == ["r", "q", "escape"]
    assert FeedScreen(tmp_path).refresh_interval == 1.0
    assert delta_tui.app.PHASE_NAMES == {1: "Implement", 2: "Retrospective"}


async def test_the_feed_follows_the_named_thread(tmp_path):
    claude = tmp_path / ".claude"
    write_lines(claude / "one.jsonl", [start(0, 1)])
    write_lines(claude / "two.jsonl", [start(0, 7)])
    os.utime(claude / "one.jsonl", (1_000_000, 1_000_000))
    os.utime(claude / "two.jsonl", (2_000_000, 2_000_000))
    app = project_app(tmp_path, "0", "--thread", "one")
    async with app.run_test() as pilot:
        await pilot.pause()
        assert [row[0] for row in plain_rows(app)] == ["1"]
        await open_feed(pilot)
        assert feed_rows(app)[0][1] == "M1"


async def test_feed_event_cells(tmp_path, kolkata):
    project = make_project(
        tmp_path,
        [start(0), end(50, status="a[/x]b"), start(60, 2), end(70, 2, status=5)],
        [
            prompt(1, 1, "a"),
            prompt(2, 2, "b"),
            prompt(3, 3, "c"),
            rec("tool_use", 4, tool_name="a[/x]b"),
            rec(
                "tool_use",
                5,
                tool_name="Bash",
                tool_use_id="w1",
                writes=["/b/tests/test_x.py", "/b/conftest.py"],
            ),
            rec("tool_result", 6, tool_use_id="w1"),
            rec(
                "tool_use",
                7,
                tool_name="Bash",
                tool_use_id="w2",
                writes=["/b/app/[id].tsx"],
            ),
            rec("tool_result", 8, tool_use_id="w2", tool_name="Bash", is_error=True),
            rec("stop", 9, "a"),
            rec("tool_use", 80, tool_name="Read"),
        ],
    )
    app = project_app(project)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        table = feed_table(app)
        assert [row[2] for row in feed_rows(app)] == [
            "▶ START",
            "↓ Phase 1 · Implement",
            "↓ Phase 2 · Retrospective",
            "↓ Phase 3",
            "· a[/x]b",
            "· Bash",
            "✎ test_x.py, conftest.py",
            "· Bash",
            "✗ Bash",
            "✎ [id].tsx",
            "stop",
            "◼ END (a[/x]b)",
            "▶ START",
            "◼ END ()",
            "· Read",
        ]
        assert [row[1] for row in feed_rows(app)] == ["M1"] * 12 + ["M2", "M2", "-"]
        assert all(
            isinstance(table.get_row_at(i)[2], Text) for i in range(table.row_count)
        )


async def test_feed_time_is_local(tmp_path, kolkata):
    project = make_project(
        tmp_path,
        [],
        [
            {"type": "tool_use", "timestamp": "2026-01-01T12:00:05+02:00"},
            {"type": "tool_use", "timestamp": "2026-01-01T10:00:40Z"},
        ],
    )
    app = project_app(project)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        assert [row[0] for row in feed_rows(app)] == ["15:30:05", "15:30:40"]


async def test_a_shrinking_stream_appends_no_row_twice(tmp_path):
    project = make_project(tmp_path, [start(0)], reads(3))
    app = project_app(project)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        table = feed_table(app)
        assert table.row_count == 4

        write_events(project, [])
        await refresh(pilot)
        assert table.row_count == 4

        write_events(project, reads(3))
        await refresh(pilot)
        assert table.row_count == 4

        write_events(project, reads(4))
        await refresh(pilot)
        assert table.row_count == 5


async def test_a_scrolled_feed_follows_only_from_the_bottom(tmp_path):
    project = make_project(tmp_path / "run", [start(0)], reads(40))
    app = project_app(project)
    async with app.run_test(size=(80, 24)) as pilot:
        await open_feed(pilot)
        table = feed_table(app)
        await settle(pilot, table)
        assert table.scroll_y == table.max_scroll_y > 0

        async def grow(count):
            before = table.max_scroll_y
            write_events(project, reads(count))
            await refresh(pilot)
            await settle(pilot, table)
            assert table.row_count == count + 1
            assert table.max_scroll_y > before

        await grow(45)
        assert table.scroll_y == table.max_scroll_y

        await pilot.press("up")
        await settle(pilot, table)
        y = table.scroll_y
        assert y < table.max_scroll_y
        await grow(50)
        assert table.scroll_y == y

        await pilot.press("ctrl+end")
        await settle(pilot, table)
        await grow(55)
        assert table.scroll_y == table.max_scroll_y

        (project / ".claude").rename(tmp_path / "away")
        await refresh(pilot)
        await settle(pilot, table)
        assert table.row_count == 57
        assert ".claude directory not found" in feed_rows(app)[-1][2]
        assert table.scroll_y == table.max_scroll_y


@pytest.mark.parametrize("name", ["run", "a[/x]b"])
async def test_feed_error_row_appears_once(tmp_path, name):
    project = tmp_path / name
    app = project_app(project)
    async with app.run_test(size=(200, 24)) as pilot:
        await open_feed(pilot)
        message = f".claude directory not found: {project / '.claude'}"
        assert feed_rows(app) == [["-", "-", message]]
        assert isinstance(feed_table(app).get_row_at(0)[2], Text)
        await refresh(pilot)
        await refresh(pilot)
        assert feed_rows(app) == [["-", "-", message]]


async def test_feed_error_row_around_successful_loads(tmp_path):
    project = tmp_path / "run"
    claude = project / ".claude"
    hidden = tmp_path / "hidden"
    events = len(load_feed(SAMPLE_RUN))
    app = project_app(project)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        assert feed_table(app).row_count == 1

        shutil.copytree(SAMPLE_RUN / ".claude", claude)
        await refresh(pilot)
        assert feed_table(app).row_count == 1 + events

        claude.rename(hidden)
        await refresh(pilot)
        await refresh(pilot)
        assert feed_table(app).row_count == 1 + events + 1


async def test_feed_over_an_unreadable_stream(tmp_path):
    (tmp_path / ".claude" / "gamma-thread.jsonl").mkdir(parents=True)
    app = project_app(tmp_path)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        [row] = feed_rows(app)
        assert "gamma-thread.jsonl" in row[2]


# -- auto-refresh ----------------------------------------------------------------


@pytest.fixture
def intervals(monkeypatch):
    """Every `(screen, callback)` a screen sets an interval for, bar Textual's own."""
    wired = []
    original = Screen.set_interval

    def spy(self, interval, callback=None, **kwargs):
        # Every Textual screen keeps a repaint timer of its own.
        if getattr(callback, "__name__", "") != "_on_timer_update":
            wired.append((self, callback))
        return original(self, interval, callback, **kwargs)

    monkeypatch.setattr(Screen, "set_interval", spy)
    return wired


@pytest.fixture
def loads(monkeypatch):
    """How often the app has called each of its three readers."""
    counts = {"list_projects": 0, "load_rollup": 0, "load_feed": 0}
    for name in counts:

        def counting(*args, _name=name, _real=getattr(delta_tui.app, name), **kwargs):
            counts[_name] += 1
            return _real(*args, **kwargs)

        monkeypatch.setattr(delta_tui.app, name, counting)
    return counts


async def assert_reads_nothing(pilot, loads, name):
    await pilot.pause()
    before = loads[name]
    await pilot.pause(0.3)
    assert loads[name] == before


async def assert_reads_again(pilot, loads, name):
    before = loads[name]
    await pilot.pause(0.3)
    assert loads[name] > before


async def test_a_zero_interval_schedules_nothing(tmp_path, intervals, loads):
    app = browser(three_projects(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        for key, name in (
            (None, "list_projects"),
            ("enter", "load_rollup"),
            ("f", "load_feed"),
        ):
            if key:
                await pilot.press(key)
                await pilot.pause()
            before = loads[name]
            await refresh(pilot)
            assert loads[name] == before + 1
    assert intervals == []

    app = project_app(SAMPLE_RUN)
    async with app.run_test() as pilot:
        await open_feed(pilot)
        before = dict(loads)
        await pilot.pause(0.3)
        assert loads == before
        await refresh(pilot)
        assert loads["load_feed"] == before["load_feed"] + 1
    assert intervals == []


async def test_each_screen_wires_one_interval(tmp_path, intervals):
    app = browser(three_projects(tmp_path), interval="60")
    async with app.run_test() as pilot:
        await pilot.pause()
        screens = [app.screen]
        for key in ("enter", "f"):
            await pilot.press(key)
            await pilot.pause()
            screens.append(app.screen)
    assert [type(s) for s in screens] == [SelectionScreen, RollupScreen, FeedScreen]
    assert intervals == [(screen, screen._load) for screen in screens]


async def test_a_covered_browser_reads_nothing(tmp_path, loads):
    app = browser(three_projects(tmp_path), interval="0.05")
    async with app.run_test() as pilot:
        await pilot.pause()
        await assert_reads_again(pilot, loads, "list_projects")
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        await assert_reads_nothing(pilot, loads, "list_projects")
        await assert_reads_again(pilot, loads, "load_rollup")
        await pilot.press("escape")
        await pilot.pause()
        await assert_reads_again(pilot, loads, "list_projects")


async def test_a_covered_rollup_and_feed_read_nothing(loads):
    app = project_app(SAMPLE_RUN, "0.05")
    async with app.run_test() as pilot:
        await open_feed(pilot)
        await assert_reads_nothing(pilot, loads, "load_rollup")
        await assert_reads_again(pilot, loads, "load_feed")

        await app.push_screen(Screen())
        await assert_reads_nothing(pilot, loads, "load_feed")
        await app.pop_screen()
        await assert_reads_again(pilot, loads, "load_feed")

        await pilot.press("escape")
        await pilot.pause()
        await assert_reads_again(pilot, loads, "load_rollup")


@pytest.mark.parametrize(
    ("fixture", "keys", "reader"),
    [
        (SAMPLE_RUN, (), "load_rollup"),
        (SAMPLE_RUN, ("f",), "load_feed"),
        (SAMPLE_ROOT, (), "list_projects"),
    ],
    ids=["rollup", "feed", "browser"],
)
async def test_polling_changes_no_file(tmp_path, loads, fixture, keys, reader):
    project = Path(shutil.copytree(fixture, tmp_path / "copy"))

    def snapshot():
        return {
            path: (path.is_file() and path.read_bytes(), path.stat().st_mtime_ns)
            for path in [project, *project.rglob("*")]
        }

    before = snapshot()
    app = (
        browser(project, "0.05")
        if reader == "list_projects"
        else project_app(project, "0.05")
    )
    async with app.run_test() as pilot:
        await pilot.pause()
        if keys:
            await pilot.press(*keys)
            await pilot.pause()
        await assert_reads_again(pilot, loads, reader)
        await refresh(pilot)
    assert snapshot() == before


def test_source_names_no_watcher_or_thread():
    package = Path(delta_tui.app.__file__).parent
    for module in ("app.py", "data.py"):
        source = (package / module).read_text(encoding="utf-8")
        for banned in ("watchdog", "inotify", "threading"):
            assert banned not in source


async def test_browser_cursor_holds_across_a_load_and_clamps(tmp_path):
    root = three_projects(tmp_path)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down", "down")
        app.screen._load()
        await pilot.pause()
        assert projects_table(app).cursor_row == 2
        shutil.rmtree(root / "beta")
        shutil.rmtree(root / "gamma")
        app.screen._load()
        await pilot.pause()
        assert projects_table(app).cursor_row == 0
