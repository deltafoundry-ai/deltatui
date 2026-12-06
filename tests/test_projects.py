"""Tests for project discovery (data.py) and the project browser (app.py), milestone 3."""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
from pathlib import Path

import pytest
from rich.text import Text
from textual.coordinate import Coordinate
from textual.widgets import DataTable

import delta_tui
from delta_tui import ProjectInfo, list_projects
from delta_tui.app import (
    DeltaTuiApp,
    RollupScreen,
    SelectionScreen,
    _restore_cursor,
    build_app,
    parse_arguments,
)

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"


# ----------------------------------------------------------------------------- helpers


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


def life(*records) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def ms_start(i: int, ts: str = "2026-08-01T09:00:00Z") -> dict:
    return {"event_type": "MILESTONE_START", "milestone_index": i, "timestamp": ts}


def ms_end(i: int, ts: str = "2026-08-01T09:00:30Z") -> dict:
    return {
        "event_type": "MILESTONE_END",
        "milestone_index": i,
        "status": "complete",
        "duration_seconds": 30.0,
        "timestamp": ts,
    }


def make(root: Path, name: str, *records, stream: str = "t-thread.jsonl") -> Path:
    claude = root / name / ".claude"
    claude.mkdir(parents=True)
    if records:
        (claude / stream).write_text(life(*records), encoding="utf-8")
    return root / name


def copy_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


def utime_all(root: Path, name: str, when: float) -> None:
    for f in (root / name / ".claude").glob("*.jsonl"):
        os.utime(f, (when, when))


def cell(value) -> str:
    return value.plain if isinstance(value, Text) else str(value)


def table_rows(table: DataTable) -> list[list[str]]:
    return [[cell(c) for c in table.get_row_at(i)] for i in range(table.row_count)]


def projects_table(app: DeltaTuiApp) -> DataTable:
    return app.screen.query_one("#projects", DataTable)


def browser(root: Path) -> DeltaTuiApp:
    return build_app(["--root", str(root), "--refresh-interval", "0"])


# ----------------------------------------------------------------------------- data layer


def test_exports():  # (13)
    assert "ProjectInfo" in delta_tui.__all__ and "list_projects" in delta_tui.__all__
    assert [f.name for f in dataclasses.fields(ProjectInfo)] == [
        "name",
        "path",
        "milestones",
        "latest_status",
        "modified",
    ]


def test_list_projects_sample_root_unchanged():  # (13)
    before = snapshot(SAMPLE_ROOT)
    got = {p.name: p for p in list_projects(SAMPLE_ROOT)}
    assert sorted(got) == ["alpha", "beta"]
    assert (got["alpha"].milestones, got["alpha"].latest_status) == (2, "complete")
    assert (got["beta"].milestones, got["beta"].latest_status) == (1, "")
    assert got["alpha"].path == SAMPLE_ROOT / "alpha"
    assert snapshot(SAMPLE_ROOT) == before


def test_plain_file_ignored(tmp_path):  # (13)
    root = copy_root(tmp_path)
    (root / "plain.txt").write_text("x")
    assert sorted(p.name for p in list_projects(root)) == ["alpha", "beta"]


@pytest.mark.parametrize("newer", ["alpha", "beta"])
def test_order_newest_first(tmp_path, newer):  # (14) decisive item first in one case, last in the other
    root = copy_root(tmp_path)
    older = "beta" if newer == "alpha" else "alpha"
    utime_all(root, older, 1_000_000_000)
    utime_all(root, newer, 1_100_000_000)
    assert [p.name for p in list_projects(root)] == [newer, older]
    assert list_projects(root)[0].modified == 1_100_000_000


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores chmod 000")
def test_unstattable_subdir_skipped(tmp_path):  # (15)
    root = copy_root(tmp_path)
    locked = make(root, "locked", ms_start(1))
    locked.chmod(0)
    try:
        got = list_projects(root)
    finally:
        locked.chmod(0o755)
    assert sorted(p.name for p in got) == ["alpha", "beta"]


def test_name_tie_break(tmp_path):  # (16)
    root = tmp_path / "root"
    root.mkdir()
    for name in ("zeta", "beta", "alpha", "gamma"):
        make(root, name, ms_start(1))
        utime_all(root, name, 1_000_000_000)
    assert [p.name for p in list_projects(root)] == ["alpha", "beta", "gamma", "zeta"]


@pytest.mark.parametrize("newest", ["a.jsonl", "b.jsonl", "c.jsonl"])
def test_modified_is_newest_stream(tmp_path, newest):  # (17)
    proj = make(tmp_path, "p", ms_start(1), stream="a.jsonl")
    for n in ("b.jsonl", "c.jsonl"):
        (proj / ".claude" / n).write_text("")
    for n in ("a.jsonl", "b.jsonl", "c.jsonl"):
        os.utime(proj / ".claude" / n, (1_000_000_000, 1_000_000_000))
    os.utime(proj / ".claude" / newest, (1_200_000_000, 1_200_000_000))
    (info,) = list_projects(tmp_path)
    assert info.modified == 1_200_000_000


def test_no_jsonl_modified_zero_sorts_last(tmp_path):  # (18)
    make(tmp_path, "empty")  # a .claude/ with no stream
    make(tmp_path, "zzz", ms_start(1))
    utime_all(tmp_path, "zzz", 1_000_000_000)
    got = list_projects(tmp_path)
    assert [p.name for p in got] == ["zzz", "empty"]
    assert (got[1].modified, got[1].milestones, got[1].latest_status) == (0.0, 0, "")


def test_unreadable_lifecycle_degrades_one_project(tmp_path):  # (19)
    root = copy_root(tmp_path)
    gamma = make(root, "gamma")
    (gamma / ".claude" / "gamma-thread.jsonl").mkdir()
    got = {p.name: p for p in list_projects(root)}
    assert sorted(got) == ["alpha", "beta", "gamma"]
    assert (got["gamma"].milestones, got["gamma"].latest_status) == (0, "")
    assert got["alpha"].milestones == 2


def test_latest_status_is_last_window(tmp_path):  # (20)
    proj = make(tmp_path, "p", ms_start(1), ms_start(2, "2026-08-01T09:05:00Z"))
    (info,) = list_projects(tmp_path)
    assert (info.milestones, info.latest_status) == (2, "")
    with open(proj / ".claude" / "t-thread.jsonl", "a") as fh:
        fh.write(life(ms_end(2, "2026-08-01T09:06:00Z")))
    (info,) = list_projects(tmp_path)
    assert info.latest_status == "complete"


def test_missing_root_raises(tmp_path):
    with pytest.raises(OSError):
        list_projects(tmp_path / "nope")


def test_restore_cursor_clamps():
    class FakeTable:
        def __init__(self, n):
            self.row_count = n
            self.cursor_coordinate = Coordinate(0, 0)

    t = FakeTable(3)
    _restore_cursor(t, Coordinate(9, 2))
    assert t.cursor_coordinate == Coordinate(2, 0)
    t = FakeTable(3)
    _restore_cursor(t, None)
    assert t.cursor_coordinate == Coordinate(0, 0)
    t = FakeTable(0)
    _restore_cursor(t, Coordinate(5, 0))
    assert t.cursor_coordinate == Coordinate(0, 0)


# ----------------------------------------------------------------------------- static contract


def test_defaults():  # (27) (28)
    assert SelectionScreen(Path(".")).refresh_interval == 1.0
    assert RollupScreen(Path(".")).refresh_interval == 1.0
    assert DeltaTuiApp().refresh_interval == 1.0
    assert DeltaTuiApp(root=Path("."), ansi_color=True).ansi_color is True
    assert build_app(["--project", "rel"]).project_dir == Path("rel")
    assert build_app([]).project_dir is None


def test_parse_arguments_new_flags():
    args = parse_arguments([])
    assert (args.project, args.root, args.refresh_interval) == (None, ".", 1.0)
    args = parse_arguments(["--root", "/r", "--refresh-interval", "0"])
    assert (args.root, args.refresh_interval) == ("/r", 0.0)
    assert isinstance(args.root, str)


def test_help_text(capsys):  # (29)
    with pytest.raises(SystemExit):
        parse_arguments(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert out.startswith("usage: deltatui ")
    for text in (
        "open this project's rollup directly (default: browse)",
        "directory of projects to browse (default: .)",
        "seconds between automatic reloads; 0 disables (default: 1.0)",
        "named thread stream",
    ):
        assert text in out
    for flag in ("--project", "--root", "--refresh-interval", "--thread"):
        assert flag in out


# ----------------------------------------------------------------------------- browser, headless


async def test_browser_rows_and_quit(monkeypatch):  # (21) (26)
    calls: list[int] = []

    async def spy(self):
        calls.append(1)

    monkeypatch.setattr(DeltaTuiApp, "action_quit", spy)
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        table = projects_table(app)
        assert table.cursor_type == "row"
        assert [str(c.label) for c in table.columns.values()] == ["Project", "Milestones", "Status"]
        assert sorted(table_rows(table)) == [["alpha", "2", "complete"], ["beta", "1", "(open)"]]
        await pilot.press("q")
        await pilot.pause()
    assert calls == [1]


async def test_none_status_and_unreadable_rollup(tmp_path):  # (19) (26)
    root = copy_root(tmp_path)
    make(root, "nostream")
    gamma = make(root, "gamma")
    (gamma / ".claude" / "gamma-thread.jsonl").mkdir()
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = {r[0]: r for r in table_rows(projects_table(app))}
        assert got["nostream"] == ["nostream", "0", "(none)"]
        assert got["gamma"] == ["gamma", "0", "(none)"]
        assert got["alpha"][2] == "complete" and got["beta"][2] == "(open)"
        # the unreadable project's rollup shows one explanatory row
        projects_table(app).move_cursor(row=projects_table(app).get_row_index("gamma"))
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.query_one("#rollup", DataTable).row_count == 1


async def test_empty_root_row(tmp_path):  # (22) (24)
    app = browser(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = projects_table(app)
        assert table.row_count == 1
        first = table.get_row_at(0)[0]
        assert isinstance(first, Text)
        assert str(first) == f"(no projects under {tmp_path})"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        assert len(app.screen_stack) == 2  # default screen + browser, nothing pushed


async def test_missing_root_row(tmp_path):  # (22)
    root = tmp_path / "nope"
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = projects_table(app)
        assert table.row_count == 1
        first = table.get_row_at(0)[0]
        assert isinstance(first, Text)
        assert str(first) == f"(cannot list {root})"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)


async def test_markup_root_renders_as_written(tmp_path):  # (22)
    empty = tmp_path / "e[" / "x]e"  # the path reads ``<tmp_path>/e[/x]e``
    empty.mkdir(parents=True)
    assert "[/x]" in str(empty)
    app = browser(empty)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert str(projects_table(app).get_row_at(0)[0]) == f"(no projects under {empty})"
    missing = tmp_path / "m[" / "x]m"
    app = browser(missing)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert str(projects_table(app).get_row_at(0)[0]) == f"(cannot list {missing})"


async def test_enter_pushes_rollup(tmp_path):  # (23)
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.refresh_interval == 0.0


async def test_enter_off_first_row_then_escape_restores_cursor(tmp_path):  # (25)
    root = copy_root(tmp_path)
    utime_all(root, "alpha", 1_100_000_000)
    utime_all(root, "beta", 1_000_000_000)  # alpha first, beta second
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, SelectionScreen)
        await pilot.press("down")
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
        assert app.screen.project_dir == root / "beta"
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen
        table = projects_table(app)
        assert table.cursor_coordinate.row == 1
        assert table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value == "beta"


async def test_project_mode_escape_stays():  # (25)
    app = build_app(["--project", str(SAMPLE_ROOT / "alpha"), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, RollupScreen)
        assert screen.check_action("back", ()) is False
        assert screen.check_action("refresh", ()) is True
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen


async def test_back_enabled_from_browser(tmp_path):  # (25)
    app = browser(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert app.screen.check_action("back", ()) is True


async def test_reload_keeps_cursor_and_clamps(tmp_path):  # _restore_cursor on reload
    root = copy_root(tmp_path)
    utime_all(root, "alpha", 1_100_000_000)
    utime_all(root, "beta", 1_000_000_000)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("down")
        await pilot.press("r")
        await pilot.pause()
        table = projects_table(app)
        assert table.row_count == 2 and table.cursor_coordinate.row == 1
        shutil.rmtree(root / "beta")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 and table.cursor_coordinate.row == 0


async def test_interval_timer_reloads(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    app = build_app(["--root", str(root), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause()
        assert str(projects_table(app).get_row_at(0)[0]).startswith("(no projects")
        make(root, "late", ms_start(1))
        for _ in range(40):
            await pilot.pause(0.05)
            if table_rows(projects_table(app))[0][0] == "late":
                break
        assert table_rows(projects_table(app)) == [["late", "1", "(open)"]]


async def test_browsing_leaves_files_unchanged(tmp_path):
    root = copy_root(tmp_path)
    before = snapshot(root)
    app = browser(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.press("r")
        await pilot.pause()
    assert snapshot(root) == before
