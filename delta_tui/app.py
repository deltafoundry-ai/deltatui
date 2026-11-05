"""Textual app: a read-only milestone rollup over a Phoenix Factory build."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from textual.app import App, ComposeResult
from textual.coordinate import Coordinate
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header

from delta_tui.data import FollowEvent, ProjectInfo, list_projects, load_feed, load_rollup


def _restore_cursor(table: DataTable, prev: Coordinate | None) -> None:
    """Re-seat the cursor at `prev`, its row clamped into the table's rows."""
    if prev is None or table.row_count == 0:
        return
    table.move_cursor(row=min(prev.row, table.row_count - 1), column=prev.column)


class RollupScreen(Screen):
    """The milestone rollup table."""

    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("q", "app.quit", "Quit"),
        ("escape", "back", "Back"),
        ("f", "feed", "Feed"),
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

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "back":
            return any(isinstance(s, SelectionScreen) for s in self.app.screen_stack)
        return True

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_feed(self) -> None:
        self.app.push_screen(
            FeedScreen(
                self.project_dir, self.thread, refresh_interval=self.refresh_interval
            )
        )

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="rollup", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#rollup", DataTable)
        table.add_columns("M#", "Status", "Duration", "Tools", "Errors", "Phases")
        self._load()
        if self.refresh_interval > 0:
            self.set_interval(self.refresh_interval, self._load)

    def _load(self) -> None:
        table = self.query_one("#rollup", DataTable)
        table.clear()
        try:
            rollups = load_rollup(self.project_dir, self.thread)
        except OSError as exc:
            table.add_row("-", str(exc), "-", "-", "-", "-")
            return
        for rollup in rollups:
            if rollup.status:
                status = str(rollup.status)
                if rollup.duration_s is None:
                    duration = "-"
                else:
                    duration = "{:.1f}s".format(rollup.duration_s)
            else:
                status = "(open)"
                duration = "-"
            table.add_row(
                str(rollup.index),
                status,
                duration,
                str(rollup.tool_calls),
                str(rollup.errors),
                str(rollup.phases),
            )

    def action_refresh(self) -> None:
        self._load()


def _feed_label(event: FollowEvent) -> str:
    if event.kind == "milestone_start":
        return "▶ START"
    if event.kind == "milestone_end":
        return f"◼ END ({event.label})"
    if event.kind == "tool":
        return f"✗ {event.label}" if event.is_error else f"· {event.label}"
    if event.kind == "prompt":
        return f"↓ prompt [Phase {event.phase}]"
    return event.kind


class FeedScreen(Screen):
    """The append-only event feed."""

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
        self._last_load_failed: bool = False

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
        follow = table.is_vertical_scroll_end
        try:
            events = load_feed(self.project_dir, self.thread)
        except OSError as exc:
            if not self._last_load_failed:
                table.add_row("-", "-", str(exc))
            self._last_load_failed = True
        else:
            self._last_load_failed = False
            for event in events[self._seen :]:
                milestone = "-" if event.milestone is None else f"M{event.milestone}"
                table.add_row(
                    event.ts.strftime("%H:%M:%S"), milestone, _feed_label(event)
                )
            self._seen = len(events)
        if follow:
            table.scroll_end(animate=False)

    def action_refresh(self) -> None:
        self._load()


class SelectionScreen(Screen):
    """The project browser: one row per build under a root."""

    BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]

    def __init__(self, root: Path, refresh_interval: float = 2.0) -> None:
        super().__init__()
        self.root = root
        self.refresh_interval = refresh_interval
        self._projects: dict[str, ProjectInfo] = {}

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
        table.clear()
        self._projects = {}
        try:
            infos = list_projects(self.root)
        except OSError:
            table.add_row(f"(cannot list {self.root})", "-", "-")
            _restore_cursor(table, prev)
            return
        if not infos:
            table.add_row(f"(no projects under {self.root})", "-", "-")
            _restore_cursor(table, prev)
            return
        for info in infos:
            if info.latest_status:
                status = info.latest_status
            elif info.milestones > 0:
                status = "(open)"
            else:
                status = "(none)"
            self._projects[info.name] = info
            table.add_row(info.name, str(info.milestones), status, key=info.name)
        _restore_cursor(table, prev)

    def action_refresh(self) -> None:
        self._load()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        info = self._projects.get(key) if key is not None else None
        if info is None:
            return
        self.app.push_screen(
            RollupScreen(info.path, refresh_interval=self.refresh_interval)
        )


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
        self.root = root if root is not None else Path(".")
        self.refresh_interval = refresh_interval

    def on_mount(self) -> None:
        if self.project_dir is not None:
            self.push_screen(
                RollupScreen(
                    self.project_dir,
                    thread=self.thread,
                    refresh_interval=self.refresh_interval,
                )
            )
        else:
            self.push_screen(
                SelectionScreen(self.root, refresh_interval=self.refresh_interval)
            )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="delta-tui", description="Read-only rollup of a Phoenix Factory build."
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Open this project directly (default: browse --root)",
    )
    parser.add_argument(
        "--root", default=".", help="Directory of builds to browse (default: .)"
    )
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=2.0,
        help="Seconds between re-reads; 0 disables (default: 2.0)",
    )
    parser.add_argument(
        "--thread", default=None, help="Lifecycle thread name (default: newest)"
    )
    return parser.parse_args(argv)


def build_app(argv: list[str] | None = None) -> DeltaTuiApp:
    args = parse_arguments(argv)
    project_dir = Path(args.project) if args.project is not None else None
    return DeltaTuiApp(
        project_dir=project_dir,
        thread=args.thread,
        root=Path(args.root),
        refresh_interval=args.refresh_interval,
    )


def main(argv: list[str] | None = None) -> int:
    build_app(argv).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
