"""The read-only Textual app: its three screens and the entry point."""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.coordinate import Coordinate
from textual.events import ScreenResume, ScreenSuspend
from textual.screen import Screen
from textual.timer import Timer
from textual.widgets import DataTable, Footer, Header

from delta_tui.data import (
    FollowEvent,
    MilestoneRollup,
    ProjectInfo,
    list_projects,
    load_feed,
    load_rollup,
)

PHASE_NAMES: dict[int, str] = {1: "Implement", 2: "Retrospective"}

_COLUMNS = (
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
)


def _seconds(value: float | None, digits: int = 0) -> str:
    return "-" if value is None else f"{value:.{digits}f}s"


def _cells(rollup: MilestoneRollup) -> tuple[str | Text, ...]:
    """One row's cells; the status is a `Text` so that it is never read as markup."""
    return (
        str(rollup.index),
        Text(rollup.status or rollup.activity or "(open)"),
        _seconds(rollup.duration_s, 1),
        str(rollup.tool_calls),
        str(rollup.errors),
        str(rollup.declarations),
        _seconds(rollup.p1_llm_s),
        _seconds(rollup.p1_test_s),
        _seconds(rollup.p2_llm_s),
        _seconds(rollup.p2_test_s),
        _seconds(rollup.other_s),
    )


def _restore_cursor(
    table: DataTable, prev: Coordinate | None, key: str | None = None
) -> None:
    """Put the cursor back on the row keyed `key`, else at `prev`'s row, clamped."""
    if prev is None or not table.row_count:
        return
    if key is not None and key in table.rows:
        row = table.get_row_index(key)
    else:
        row = max(0, min(prev.row, table.row_count - 1))
    # Assignment would run the watcher, which later scrolls the view to the cursor.
    table.set_reactive(DataTable.cursor_coordinate, Coordinate(row, prev.column))
    table.refresh()


def _y_showing_cursor(table: DataTable, y: float) -> float:
    """The scroll position nearest `y` with the cursor's row below the labels."""
    rows_in_view = table.scrollable_content_region.height - table.header_height
    return max(min(y, table.cursor_row), table.cursor_row - rows_in_view + 1)


def _project_cells(info: ProjectInfo) -> tuple[Text, str, Text]:
    status = info.latest_status or ("(open)" if info.milestones > 0 else "(none)")
    return Text(info.name), str(info.milestones), Text(status)


def _event_text(event: FollowEvent) -> Text:
    """The feed's `Event` cell, a `Text` so that it is never read as markup."""
    if event.kind == "milestone_start":
        return Text("▶ START")
    if event.kind == "milestone_end":
        return Text(f"◼ END ({event.label})")
    if event.kind == "tool":
        return Text(f"{'✗' if event.is_error else '·'} {event.label}")
    if event.kind == "write":
        return Text(f"✎ {event.label}")
    if event.kind == "prompt":
        name = PHASE_NAMES.get(event.phase)
        suffix = "" if name is None else f" · {name}"
        return Text(f"↓ Phase {event.phase}{suffix}")
    return Text(event.kind)


class FeedScreen(Screen):
    """A build's events as they happened, appended to and never redrawn."""

    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("q", "app.quit", "Quit"),
        ("escape", "app.pop_screen", "Back"),
    ]

    def __init__(
        self,
        project_dir: Path,
        thread: str | None = None,
        refresh_interval: float = 1.0,
    ) -> None:
        super().__init__()
        self.project_dir = project_dir
        self.thread = thread
        self.refresh_interval = refresh_interval
        self._seen: int = 0
        self._timer: Timer | None = None
        self._last_load_failed: bool = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="feed", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#feed", DataTable).add_columns("Time", "M#", "Event")
        self._load()
        if self.refresh_interval > 0:
            self._timer = self.set_interval(self.refresh_interval, self._load)

    def action_refresh(self) -> None:
        self._load()

    def on_screen_suspend(self, event: ScreenSuspend) -> None:
        if self._timer is not None:
            self._timer.pause()

    def on_screen_resume(self, event: ScreenResume) -> None:
        if self._timer is not None:
            self._timer.resume()

    def _load(self) -> None:
        """Append the events not yet shown, following the bottom if the view is there."""
        table = self.query_one("#feed", DataTable)
        was_at_bottom = table.is_vertical_scroll_end
        try:
            events = load_feed(self.project_dir, self.thread)
        except OSError as exc:
            if not self._last_load_failed:
                table.add_row("-", "-", Text(str(exc)))
                self._last_load_failed = True
        else:
            self._last_load_failed = False
            for event in events[self._seen :]:
                table.add_row(
                    event.ts.astimezone().strftime("%H:%M:%S"),
                    "-" if event.milestone is None else f"M{event.milestone}",
                    _event_text(event),
                )
            self._seen = max(self._seen, len(events))
        if was_at_bottom:
            table.scroll_end(animate=False)


class RollupScreen(Screen):
    """A build's milestones, one inert row each."""

    BINDINGS = [
        ("r", "refresh", "Refresh"),
        ("q", "app.quit", "Quit"),
        ("f", "feed", "Feed"),
        ("escape", "back", "Back"),
    ]

    def __init__(
        self,
        project_dir: Path,
        thread: str | None = None,
        refresh_interval: float = 1.0,
    ) -> None:
        super().__init__()
        self.project_dir = project_dir
        self.thread = thread
        self.refresh_interval = refresh_interval
        self._timer: Timer | None = None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool:
        """Offer `back` only when there is a browser to go back to."""
        if action != "back":
            return True
        return any(
            isinstance(screen, SelectionScreen) for screen in self.app.screen_stack
        )

    def action_back(self) -> None:
        self.app.pop_screen()

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="rollup", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#rollup", DataTable).add_columns(*_COLUMNS)
        self._load()
        if self.refresh_interval > 0:
            self._timer = self.set_interval(self.refresh_interval, self._load)

    def action_refresh(self) -> None:
        self._load()

    def action_feed(self) -> None:
        self.app.push_screen(
            FeedScreen(
                self.project_dir,
                self.thread,
                refresh_interval=self.refresh_interval,
            )
        )

    def on_screen_suspend(self, event: ScreenSuspend) -> None:
        if self._timer is not None:
            self._timer.pause()

    def on_screen_resume(self, event: ScreenResume) -> None:
        if self._timer is not None:
            self._timer.resume()

    def _load(self) -> None:
        """Re-read the project and redraw, leaving the view where it was."""
        table = self.query_one("#rollup", DataTable)
        # `clear()` sends the view to the top left.
        x, y = table.scroll_target_x, table.scroll_target_y
        table.clear()
        try:
            rollups = load_rollup(
                self.project_dir, self.thread, now=datetime.now(timezone.utc)
            )
        except OSError as exc:
            table.add_row(
                "-", Text(str(exc)), "-", "-", "-", "-", "-", "-", "-", "-", "-"
            )
        else:
            for rollup in rollups:
                table.add_row(*_cells(rollup))
        table.scroll_to(x, y, animate=False, immediate=True)


class SelectionScreen(Screen):
    """The projects under a workspace root; selecting one opens its rollup."""

    BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]

    def __init__(self, root: Path, refresh_interval: float = 1.0) -> None:
        super().__init__()
        self.root = root
        self.refresh_interval = refresh_interval
        self._projects: dict[str, ProjectInfo] = {}
        self._timer: Timer | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="projects", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#projects", DataTable)
        table.add_columns("Project", "Milestones", "Status")
        self._load()
        if self.refresh_interval > 0:
            self._timer = self.set_interval(self.refresh_interval, self._load)

    def action_refresh(self) -> None:
        self._load()

    def on_screen_suspend(self, event: ScreenSuspend) -> None:
        if self._timer is not None:
            self._timer.pause()

    def on_screen_resume(self, event: ScreenResume) -> None:
        if self._timer is not None:
            self._timer.resume()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        info = self._projects.get(event.row_key.value)
        if info is not None:
            self.app.push_screen(
                RollupScreen(info.path, refresh_interval=self.refresh_interval)
            )

    def _load(self) -> None:
        """Re-list the root, keeping the cursor on its project and the view in place."""
        table = self.query_one("#projects", DataTable)
        prev = table.cursor_coordinate
        key = None
        if table.row_count:
            key = table.coordinate_to_cell_key(prev).row_key.value
        x, y = table.scroll_target_x, table.scroll_target_y
        followed = table.row_count > 0 and _y_showing_cursor(table, y) == y

        # `clear()` assigns (0, 0); already being there, no watcher runs.
        table.set_reactive(DataTable.cursor_coordinate, Coordinate(0, 0))
        table.clear()
        self._projects = {}
        try:
            projects = list_projects(self.root)
        except OSError:
            table.add_row(Text(f"(cannot list {self.root})"), "-", "-")
        else:
            for info in projects:
                table.add_row(*_project_cells(info), key=info.name)
                self._projects[info.name] = info
            if not projects:
                table.add_row(Text(f"(no projects under {self.root})"), "-", "-")

        _restore_cursor(table, prev, key)
        table.scroll_to(
            x,
            _y_showing_cursor(table, y) if followed else y,
            animate=False,
            immediate=True,
        )
        if followed:
            # Until the new rows are laid out, a scroll is limited by the old size.
            table.call_after_refresh(self._keep_cursor_in_view, table, y)

    def _keep_cursor_in_view(self, table: DataTable, y: float) -> None:
        table.scroll_to(
            y=_y_showing_cursor(table, y), animate=False, immediate=True
        )


class DeltaTuiApp(App):
    """A read-only view of one build, or of the builds under a root."""

    TITLE = "Delta TUI"

    def __init__(
        self,
        project_dir: Path | None = None,
        thread: str | None = None,
        root: Path | None = None,
        refresh_interval: float = 1.0,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.project_dir = project_dir
        self.thread = thread
        self.root = root
        self.refresh_interval = refresh_interval

    def on_mount(self) -> None:
        if self.project_dir is not None:
            screen: Screen = RollupScreen(
                self.project_dir,
                self.thread,
                refresh_interval=self.refresh_interval,
            )
        else:
            root = Path(".") if self.root is None else self.root
            screen = SelectionScreen(root, refresh_interval=self.refresh_interval)
        self.push_screen(screen)


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="deltatui")
    parser.add_argument(
        "--project",
        default=None,
        help="open this project's rollup directly (default: browse)",
    )
    parser.add_argument("--thread", default=None, help="named thread stream")
    parser.add_argument(
        "--root", default=".", help="directory of projects to browse (default: .)"
    )
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=1.0,
        help="seconds between automatic reloads; 0 disables (default: 1.0)",
    )
    return parser.parse_args(argv)


def build_app(argv: list[str] | None = None) -> DeltaTuiApp:
    args = parse_arguments(argv)
    return DeltaTuiApp(
        project_dir=None if args.project is None else Path(args.project),
        thread=args.thread,
        root=Path(args.root),
        refresh_interval=args.refresh_interval,
    )


def main(argv: list[str] | None = None) -> int:
    build_app(argv).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
