"""Textual app: the read-only per-milestone rollup screen and CLI entry point."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from textual.app import App, ComposeResult
from textual.coordinate import Coordinate
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header

from delta_tui.data import (
    FollowEvent,
    MilestoneRollup,
    ProjectInfo,
    list_projects,
    load_feed,
    load_rollup,
)

PHASE_NAMES = {1: "Implement", 2: "Retrospective"}

COLUMNS = ("M#", "Status", "Duration", "Tools", "Errors", "P1", "P2", "Test", "Other", "Model")


def _phase_cell(value: float | None) -> str:
    return "-" if value is None else "{:.0f}s".format(value)


def _rollup_row(rollup: MilestoneRollup) -> tuple[str, ...]:
    is_open = rollup.status == ""
    status = "(open)" if is_open else rollup.status
    if is_open or rollup.duration_s is None:
        duration = "-"
    else:
        duration = "{:.1f}s".format(rollup.duration_s)
    return (
        str(rollup.index),
        status,
        duration,
        str(rollup.tool_calls),
        str(rollup.errors),
        _phase_cell(rollup.phase1_s),
        _phase_cell(rollup.phase2_s),
        _phase_cell(rollup.test_s),
        _phase_cell(rollup.other_tool_s),
        _phase_cell(rollup.model_s),
    )


def _restore_cursor(table: DataTable, prev: Coordinate | None) -> None:
    """Re-seat the cursor at ``prev``, its row clamped into the current rows."""
    if prev is None or table.row_count == 0:
        return
    table.cursor_coordinate = Coordinate(min(prev.row, table.row_count - 1), prev.column)


class RollupScreen(Screen):
    """Inert per-milestone summary table."""

    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("f", "feed", "Feed"),
        ("q", "app.quit", "Quit"),
        ("escape", "back", "Back"),
    ]

    def __init__(
        self,
        project_dir: Path,
        thread: str | None = None,
        refresh_interval: float = 2.0,
    ) -> None:
        super().__init__()
        self.project_dir = project_dir
        self.thread = thread
        self.refresh_interval = refresh_interval

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="rollup", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#rollup", DataTable)
        table.add_columns(*COLUMNS)
        self._load()
        if self.refresh_interval > 0:
            self.set_interval(self.refresh_interval, self._load)

    def _load(self) -> None:
        table = self.query_one("#rollup", DataTable)
        table.clear()
        try:
            rollups = load_rollup(self.project_dir, self.thread)
        except OSError as exc:
            table.add_row("-", str(exc), "-", "-", "-", "-", "-", "-", "-", "-")
            return
        for rollup in rollups:
            table.add_row(*_rollup_row(rollup))

    def action_refresh(self) -> None:
        self._load()

    def action_feed(self) -> None:
        self.app.push_screen(
            FeedScreen(self.project_dir, self.thread, refresh_interval=self.refresh_interval)
        )

    def action_back(self) -> None:
        self.app.pop_screen()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "back":
            return any(isinstance(screen, SelectionScreen) for screen in self.app.screen_stack)
        return True


def _feed_event_cell(event: FollowEvent) -> str:
    if event.kind == "milestone_start":
        return "▶ START"
    if event.kind == "milestone_end":
        return f"◼ END ({event.label})"
    if event.kind == "tool":
        return f"✗ {event.label}" if event.is_error else f"· {event.label}"
    if event.kind == "prompt":
        if event.phase in PHASE_NAMES:
            return f"↓ Phase {event.phase} · {PHASE_NAMES[event.phase]}"
        return f"↓ Phase {event.phase}"
    if event.kind == "stop":
        return "stop"
    return event.kind


class FeedScreen(Screen):
    """Inert, append-only chronological timeline of a project's events."""

    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("q", "app.quit", "Quit"),
        ("escape", "app.pop_screen", "Back"),
    ]

    def __init__(
        self,
        project_dir: Path,
        thread: str | None = None,
        refresh_interval: float = 2.0,
    ) -> None:
        super().__init__()
        self.project_dir = project_dir
        self.thread = thread
        self.refresh_interval = refresh_interval
        self._seen: int = 0
        self._in_error_run: bool = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="feed", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#feed", DataTable)
        table.add_columns("Time", "M#", "Event")
        self._load()
        if self.refresh_interval > 0:
            self.set_interval(self.refresh_interval, self._load)

    def _load(self) -> None:
        table = self.query_one("#feed", DataTable)
        at_bottom = table.is_vertical_scroll_end
        try:
            events = load_feed(self.project_dir, self.thread)
        except OSError as exc:
            if not self._in_error_run:
                table.add_row("-", "-", str(exc))
                self._in_error_run = True
                if at_bottom:
                    table.scroll_end(animate=False)
            return
        self._in_error_run = False
        new_events = events[self._seen:]
        self._seen = len(events)
        for event in new_events:
            table.add_row(
                event.ts.strftime("%H:%M:%S"),
                f"M{event.milestone}" if event.milestone is not None else "-",
                _feed_event_cell(event),
            )
        if at_bottom:
            table.scroll_end(animate=False)

    def action_refresh(self) -> None:
        self._load()


class SelectionScreen(Screen):
    """Browser over the builds under a workspace root; Enter drills into one."""

    BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]

    def __init__(self, root: Path, refresh_interval: float = 2.0) -> None:
        super().__init__()
        self.root = root
        self.refresh_interval = refresh_interval
        self._infos: dict[str, ProjectInfo] = {}

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="projects", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#projects", DataTable)
        table.add_columns("Project", "Milestones", "Status")
        self._load()
        if self.refresh_interval > 0:
            self.set_interval(self.refresh_interval, self._load)

    def _load(self) -> None:
        table = self.query_one("#projects", DataTable)
        prev = table.cursor_coordinate
        table.clear(columns=False)
        self._infos = {}
        try:
            projects = list_projects(self.root)
        except OSError:
            table.add_row(f"(cannot list {self.root})", "-", "-")
            _restore_cursor(table, prev)
            return
        if not projects:
            table.add_row(f"(no projects under {self.root})", "-", "-")
            _restore_cursor(table, prev)
            return
        for info in projects:
            if info.latest_status:
                status = info.latest_status
            elif info.milestones > 0:
                status = "(open)"
            else:
                status = "(none)"
            self._infos[info.name] = info
            table.add_row(info.name, str(info.milestones), status, key=info.name)
        _restore_cursor(table, prev)

    def action_refresh(self) -> None:
        self._load()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        info = self._infos.get(key) if key is not None else None
        if info is None:
            return
        self.app.push_screen(RollupScreen(info.path, refresh_interval=self.refresh_interval))


class DeltaTuiApp(App):
    TITLE = "Delta TUI"

    def __init__(
        self,
        project_dir: Path | None = None,
        thread: str | None = None,
        root: Path | None = None,
        refresh_interval: float = 2.0,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.project_dir = project_dir
        self.thread = thread
        self.root = root
        self.refresh_interval = refresh_interval

    def on_mount(self) -> None:
        if self.project_dir is not None:
            self.push_screen(
                RollupScreen(self.project_dir, self.thread, refresh_interval=self.refresh_interval)
            )
        else:
            root = self.root if self.root is not None else Path(".")
            self.push_screen(SelectionScreen(root, refresh_interval=self.refresh_interval))


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="delta-tui")
    parser.add_argument("--root", default=".")
    parser.add_argument("--refresh-interval", type=float, default=2.0)
    parser.add_argument("--project", default=None)
    parser.add_argument("--thread", default=None)
    return parser.parse_args(argv)


def build_app(argv: list[str] | None = None) -> DeltaTuiApp:
    args = parse_arguments(argv)
    if args.project is not None:
        return DeltaTuiApp(
            project_dir=Path(args.project),
            thread=args.thread,
            refresh_interval=args.refresh_interval,
        )
    return DeltaTuiApp(root=Path(args.root), refresh_interval=args.refresh_interval)


def main(argv: list[str] | None = None) -> int:
    build_app(argv).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
