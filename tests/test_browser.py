"""Tests for build-workspace discovery and the project browser (Milestone 3)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from textual.app import App
from textual.coordinate import Coordinate
from textual.widgets import DataTable

import delta_tui
from delta_tui import app as app_mod
from delta_tui.app import (
    DeltaTuiApp,
    RollupScreen,
    SelectionScreen,
    _restore_cursor,
    build_app,
    parse_arguments,
)
from delta_tui.data import ProjectInfo, list_projects

SAMPLE_ROOT = Path(__file__).parent / "fixtures" / "sample_root"

PRIOR_EXPORTS = [
    "MilestoneWindow",
    "MilestoneRollup",
    "read_jsonl",
    "resolve_event_sources",
    "milestone_windows",
    "prompt_phase",
    "build_rollup",
    "load_rollup",
]


def ev_start(idx):
    return {"event_type": "MILESTONE_START", "milestone_index": idx,
            "timestamp": "2026-01-01T10:00:00Z"}


def ev_end(idx):
    return {"event_type": "MILESTONE_END", "milestone_index": idx, "status": "complete",
            "timestamp": "2026-01-01T10:05:00Z"}


def write_stream(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def make_proj(root: Path, name: str, lines=None, mtime=None) -> Path:
    proj = root / name
    (proj / ".claude").mkdir(parents=True)
    if lines is not None:
        stream = proj / ".claude" / f"{name}-thread.jsonl"
        write_stream(stream, lines)
        if mtime is not None:
            os.utime(stream, (mtime, mtime))
    return proj


def copy_sample(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    shutil.copytree(SAMPLE_ROOT, root)
    return root


def snapshot(root: Path):
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


def cells(table: DataTable) -> list[list[str]]:
    return [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]


# ------------------------------------------------------------------ data layer


def test_list_projects_fixture_and_read_only():
    before = snapshot(SAMPLE_ROOT)
    got = list_projects(SAMPLE_ROOT)
    assert sorted(p.name for p in got) == ["alpha", "beta"]
    by = {p.name: p for p in got}
    assert isinstance(by["alpha"], ProjectInfo)
    assert (by["alpha"].milestones, by["alpha"].latest_status) == (2, "complete")
    assert (by["beta"].milestones, by["beta"].latest_status) == (1, "")
    assert by["alpha"].path == SAMPLE_ROOT / "alpha"
    assert snapshot(SAMPLE_ROOT) == before


def test_order_newest_first_both_ways(tmp_path):
    root = copy_sample(tmp_path)
    for newer, older in (("alpha", "beta"), ("beta", "alpha")):
        for name, t in ((newer, 2_000_000_000), (older, 1_000_000_000)):
            for f in (root / name / ".claude").glob("*.jsonl"):
                os.utime(f, (t, t))
        assert [p.name for p in list_projects(root)] == [newer, older]


@pytest.mark.skipif(os.geteuid() == 0, reason="chmod 000 does not bind root")
def test_unstatable_subdir_skipped(tmp_path):
    root = copy_sample(tmp_path)
    bad = make_proj(root, "locked", [ev_start(1)])
    bad.chmod(0)
    try:
        got = list_projects(root)
    finally:
        bad.chmod(0o755)
    assert sorted(p.name for p in got) == ["alpha", "beta"]


def test_ties_break_by_name(tmp_path):
    for name in ("zeta", "beta", "alpha", "gamma"):
        make_proj(tmp_path, name, [ev_start(1)], mtime=1_500_000_000)
    assert [p.name for p in list_projects(tmp_path)] == ["alpha", "beta", "gamma", "zeta"]


def test_modified_is_newest_of_streams(tmp_path):
    proj = make_proj(tmp_path, "p")
    files = [proj / ".claude" / f"s{i}.jsonl" for i in range(3)]
    for f in files:
        write_stream(f, [ev_start(1)])
    for newest in files:
        for f in files:
            t = 2_000_000_000 if f == newest else 1_000_000_000 + files.index(f)
            os.utime(f, (t, t))
        assert list_projects(tmp_path)[0].modified == 2_000_000_000.0


def test_no_stream_modified_zero_sorts_last(tmp_path):
    make_proj(tmp_path, "aaa-empty")
    make_proj(tmp_path, "zzz-live", [ev_start(1)], mtime=1_000_000_000)
    got = list_projects(tmp_path)
    assert [p.name for p in got] == ["zzz-live", "aaa-empty"]
    assert got[1].modified == 0.0 and got[1].milestones == 0 and got[1].latest_status == ""


def test_unreadable_lifecycle_stream_degrades(tmp_path):
    root = copy_sample(tmp_path)
    gamma = make_proj(root, "gamma")
    (gamma / ".claude" / "gamma-thread.jsonl").mkdir()
    got = {p.name: p for p in list_projects(root)}
    assert set(got) == {"alpha", "beta", "gamma"}
    assert got["gamma"].milestones == 0 and got["gamma"].latest_status == ""
    assert got["alpha"].milestones == 2


def test_latest_status_is_last_window(tmp_path):
    proj = make_proj(tmp_path, "p", [ev_start(1), ev_start(2)])
    info = list_projects(tmp_path)[0]
    assert info.milestones == 2 and info.latest_status == ""
    with (proj / ".claude" / "p-thread.jsonl").open("a") as fh:
        fh.write(json.dumps(ev_end(2)) + "\n")
    info = list_projects(tmp_path)[0]
    assert info.latest_status == "complete"


def test_missing_root_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        list_projects(tmp_path / "nope")


# ------------------------------------------------------------------ exports


def test_exports_additive():
    for name in PRIOR_EXPORTS + ["ProjectInfo", "list_projects"]:
        assert name in delta_tui.__all__
        assert hasattr(delta_tui, name)
    for name in ("SelectionScreen", "RollupScreen", "DeltaTuiApp"):
        assert name not in delta_tui.__all__


# ------------------------------------------------------------------ helpers


async def test_restore_cursor_helper():
    class Host(App):
        def compose(self):
            yield DataTable(cursor_type="row")

    app = Host()
    async with app.run_test() as pilot:
        table = app.query_one(DataTable)
        table.add_columns("a", "b")
        for i in range(3):
            table.add_row(str(i), "x")
        _restore_cursor(table, Coordinate(1, 1))
        assert table.cursor_coordinate == Coordinate(1, 1)
        _restore_cursor(table, Coordinate(9, 1))
        assert table.cursor_coordinate == Coordinate(2, 1)
        _restore_cursor(table, None)
        assert table.cursor_coordinate == Coordinate(2, 1)
        table.clear()
        _restore_cursor(table, Coordinate(1, 1))
        await pilot.pause()


# ------------------------------------------------------------------ browser


def browser_app(root: Path) -> DeltaTuiApp:
    return build_app(["--root", str(root), "--refresh-interval", "0"])


async def test_browser_rows_and_quit(monkeypatch):
    calls = []

    async def spy(self):
        calls.append(1)

    monkeypatch.setattr(App, "action_quit", spy)
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        table = app.screen.query_one("#projects", DataTable)
        assert table.cursor_type == "row"
        assert [str(c.label) for c in table.columns.values()] == [
            "Project", "Milestones", "Status"]
        assert table.row_count == 2
        await pilot.press("q")
        await pilot.pause()
        assert calls == [1]


async def test_status_cells(tmp_path):
    root = copy_sample(tmp_path)
    make_proj(root, "nostream")
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        got = {r[0]: r for r in cells(app.screen.query_one("#projects", DataTable))}
    assert got["alpha"][1:] == ["2", "complete"]
    assert got["beta"][1:] == ["1", "(open)"]
    assert got["nostream"][1:] == ["0", "(none)"]


async def test_fallback_rows(tmp_path):
    app = browser_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        assert cells(table) == [[f"(no projects under {tmp_path})", "-", "-"]]
    missing = tmp_path / "missing"
    app = browser_app(missing)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        assert cells(table) == [[f"(cannot list {missing})", "-", "-"]]


async def test_enter_pushes_rollup_and_empty_row_selects_nothing(tmp_path):
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, RollupScreen)
    app = browser_app(tmp_path)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SelectionScreen)
        assert len(app.screen_stack) == 2


async def test_round_trip_restores_browser_and_cursor():
    app = browser_app(SAMPLE_ROOT)
    async with app.run_test() as pilot:
        await pilot.pause()
        browser = app.screen
        table = browser.query_one("#projects", DataTable)
        await pilot.press("down")
        await pilot.pause()
        row = table.cursor_coordinate.row
        assert row == 1
        name = str(table.get_row_at(row)[0])
        await pilot.press("enter")
        await pilot.pause()
        rollup = app.screen
        assert isinstance(rollup, RollupScreen)
        assert rollup.project_dir == SAMPLE_ROOT / name
        assert rollup.check_action("back", ()) is True
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is browser
        assert str(table.get_row_at(table.cursor_coordinate.row)[0]) == name


async def test_cursor_survives_reload_and_clamps(tmp_path):
    root = tmp_path
    for name in ("a", "b", "c"):
        make_proj(root, name, [ev_start(1)])
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        table.cursor_coordinate = Coordinate(2, 0)
        await pilot.press("r")
        await pilot.pause()
        assert table.cursor_coordinate.row == 2
        shutil.rmtree(root / "c")
        shutil.rmtree(root / "b")
        await pilot.press("r")
        await pilot.pause()
        assert table.row_count == 1 and table.cursor_coordinate.row == 0


async def test_interval_refresh_picks_up_new_project(tmp_path):
    app = build_app(["--root", str(tmp_path), "--refresh-interval", "0.05"])
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        assert table.row_count == 1
        make_proj(tmp_path, "late", [ev_start(1)])
        await pilot.pause(0.4)
        assert [r[0] for r in cells(table)] == ["late"]


async def test_project_mode_escape_is_noop(tmp_path):
    root = copy_sample(tmp_path)
    app = build_app(["--project", str(root / "alpha"), "--refresh-interval", "0"])
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, RollupScreen)
        assert screen.check_action("back", ()) is False
        assert screen.check_action("refresh", ()) is True
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is screen


async def test_unreadable_project_rollup_shows_one_row(tmp_path):
    root = copy_sample(tmp_path)
    gamma = make_proj(root, "gamma")
    (gamma / ".claude" / "gamma-thread.jsonl").mkdir()
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        table = app.screen.query_one("#projects", DataTable)
        got = {r[0]: r for r in cells(table)}
        assert got["gamma"][1:] == ["0", "(none)"]
        assert got["alpha"][1] == "2"
        app2 = build_app(["--project", str(gamma), "--refresh-interval", "0"])
    async with app2.run_test() as pilot:
        await pilot.pause()
        assert app2.screen.query_one("#rollup", DataTable).row_count == 1


# ------------------------------------------------------------------ construction / CLI


def test_defaults_and_kwargs():
    assert SelectionScreen(Path(".")).refresh_interval == 1.0
    assert RollupScreen(Path(".")).refresh_interval == 1.0
    assert DeltaTuiApp(root=Path("."), ansi_color=True).ansi_color is True
    assert DeltaTuiApp().project_dir is None


def test_parse_arguments_new_flags():
    args = parse_arguments([])
    assert args.project is None and args.root == "." and args.refresh_interval == 1.0
    args = parse_arguments(["--root", "/r", "--refresh-interval", "0"])
    assert args.root == "/r" and args.refresh_interval == 0.0
    built = build_app(["--root", "/r", "--refresh-interval", "0"])
    assert built.project_dir is None and built.root == Path("/r")
    assert built.refresh_interval == 0.0


def test_help_text(capsys):
    with pytest.raises(SystemExit):
        parse_arguments(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert out.startswith("usage: deltatui ")
    for flag, text in (
        ("--project", "open this project's rollup directly (default: browse)"),
        ("--thread", "named thread stream"),
        ("--root", "directory of projects to browse (default: .)"),
        ("--refresh-interval", "seconds between automatic reloads; 0 disables (default: 1.0)"),
    ):
        assert flag in out and text in out


def test_selection_screen_not_exported_from_app_all():
    assert app_mod.SelectionScreen is SelectionScreen


async def test_browsing_leaves_files_unchanged(tmp_path):
    root = copy_sample(tmp_path)
    before = snapshot(tmp_path)
    app = browser_app(root)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("r")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
    assert snapshot(tmp_path) == before
