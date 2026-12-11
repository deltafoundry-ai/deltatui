"""The Textual app over the read-only data layer, and its command-line entry point."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.coordinate import Coordinate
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

_COLUMNS = (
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
)
PHASE_NAMES = {1: "Implement", 2: "Retrospective"}


def _split_cell(seconds: float | None) -> str:
    """A phase-split time in whole seconds, or ``-`` if there is none."""
    return "-" if seconds is None else f"{seconds:.0f}s"


def _row_cells(rollup: MilestoneRollup) -> tuple[str | Text, ...]:
    """The ten cells of one rollup row, in column order."""
    duration = rollup.duration_s
    return (
        str(rollup.index),
        # Stream text: a ``Text`` is never parsed as markup.
        Text(rollup.status or rollup.activity or "(open)"),
        "-" if duration is None else f"{duration:.1f}s",
        str(rollup.tool_calls),
        str(rollup.errors),
        _split_cell(rollup.p1_llm_s),
        _split_cell(rollup.p1_test_s),
        _split_cell(rollup.p2_llm_s),
        _split_cell(rollup.p2_test_s),
        _split_cell(rollup.other_s),
    )


def _status_cell(info: ProjectInfo) -> Text:
    """The browser's ``Status`` cell for one project."""
    return Text(info.latest_status or ("(open)" if info.milestones else "(none)"))


def _restore_cursor(table: DataTable, prev: Coordinate | None) -> None:
    """Put the cursor back at ``prev``, its row clamped to the rows there are."""
    if prev is None or not table.row_count:
        return
    row = max(0, min(prev.row, table.row_count - 1))
    table.cursor_coordinate = Coordinate(row, prev.column)


def _event_cell(event: FollowEvent) -> Text:
    """The feed's ``Event`` cell: a ``Text``, so stream text is never markup."""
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
    return Text("stop")


def _feed_cells(event: FollowEvent) -> tuple[str, str, Text]:
    """The three cells of one feed row, in column order."""
    return (
        f"{event.ts:%H:%M:%S}",
        "-" if event.milestone is None else f"M{event.milestone}",
        _event_cell(event),
    )


class _PollingScreen(Screen):
    """A screen that polls its ``_load`` and rests while it is covered."""

    def __init__(self, refresh_interval: float) -> None:
        super().__init__()
        self.refresh_interval = refresh_interval
        self._poll_timer: Timer | None = None

    def _start_polling(self) -> None:
        if self.refresh_interval > 0:
            self._poll_timer = self.set_interval(self.refresh_interval, self._load)

    def on_screen_suspend(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.pause()

    def on_screen_resume(self) -> None:
        if self._poll_timer is not None:
            self._poll_timer.resume()


class SelectionScreen(_PollingScreen):
    """One row per project build under a root directory."""

    BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]

    def __init__(self, root: Path, refresh_interval: float = 1.0) -> None:
        super().__init__(refresh_interval)
        self.root = root
        self._projects: dict[str, ProjectInfo] = {}

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="projects", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#projects", DataTable)
        table.add_columns("Project", "Milestones", "Status")
        self._load()
        self._start_polling()

    def _load(self) -> None:
        """Re-list the projects and replace the table's rows."""
        table = self.query_one("#projects", DataTable)
        prev = table.cursor_coordinate
        table.clear()
        self._projects = {}
        # Messages hold a path: a ``Text`` is never parsed as markup.
        try:
            projects = list_projects(self.root)
        except OSError:
            table.add_row(Text(f"(cannot list {self.root})"), "-", "-")
        else:
            for info in projects:
                self._projects[info.name] = info
                table.add_row(
                    Text(info.name),
                    str(info.milestones),
                    _status_cell(info),
                    key=info.name,
                )
            if not projects:
                table.add_row(Text(f"(no projects under {self.root})"), "-", "-")
        _restore_cursor(table, prev)

    def action_refresh(self) -> None:
        self._load()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Open the selected project; a message row has no key and opens none."""
        info = self._projects.get(event.row_key.value)
        if info is None:
            return
        self.app.push_screen(
            RollupScreen(info.path, refresh_interval=self.refresh_interval)
        )


class RollupScreen(_PollingScreen):
    """One row per milestone window of a project's build."""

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
        super().__init__(refresh_interval)
        self.project_dir = project_dir
        self.thread = thread

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="rollup", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#rollup", DataTable).add_columns(*_COLUMNS)
        self._load()
        self._start_polling()

    def _load(self) -> None:
        """Re-read the streams and replace the table's rows."""
        table = self.query_one("#rollup", DataTable)
        table.clear()
        try:
            rollups = load_rollup(
                self.project_dir, self.thread, now=datetime.now(timezone.utc)
            )
            for rollup in rollups:
                table.add_row(*_row_cells(rollup))
        except OSError as exc:
            table.add_row(
                "-", Text(str(exc)), "-", "-", "-", "-", "-", "-", "-", "-"
            )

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

    def action_back(self) -> None:
        self.app.pop_screen()

    def check_action(
        self, action: str, parameters: tuple[object, ...]
    ) -> bool | None:
        """``back`` exists only when there is a browser to go back to."""
        if action == "back":
            return any(
                isinstance(screen, SelectionScreen)
                for screen in self.app.screen_stack
            )
        return True


class FeedScreen(_PollingScreen):
    """A build's events in time order, appended as they arrive."""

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
        super().__init__(refresh_interval)
        self.project_dir = project_dir
        self.thread = thread
        self._seen = 0  # events already in the table; never decreases
        self._failing = False  # the current run of failures has its row

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="feed", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#feed", DataTable).add_columns("Time", "M#", "Event")
        self._load()
        self._start_polling()

    def _load(self) -> None:
        """Append what is new; follow the bottom if the view was there."""
        table = self.query_one("#feed", DataTable)
        follow = table.is_vertical_scroll_end
        try:
            events = load_feed(self.project_dir, self.thread)
        except OSError as exc:
            if not self._failing:
                self._failing = True
                table.add_row("-", "-", Text(str(exc)))
        else:
            self._failing = False
            for event in events[self._seen :]:
                table.add_row(*_feed_cells(event))
            self._seen = max(self._seen, len(events))
        if follow:
            table.scroll_end(animate=False)

    def action_refresh(self) -> None:
        self._load()


class DeltaTuiApp(App):
    """The ``deltatui`` application."""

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
        self.root = None if root is None else Path(root)
        self.refresh_interval = refresh_interval

    def on_mount(self) -> None:
        if self.project_dir is not None:
            screen: Screen = RollupScreen(
                self.project_dir,
                thread=self.thread,
                refresh_interval=self.refresh_interval,
            )
        else:
            # Built with neither: browse ``.``, as ``--root`` does by default.
            screen = SelectionScreen(
                Path(".") if self.root is None else self.root,
                refresh_interval=self.refresh_interval,
            )
        self.push_screen(screen)


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; ``None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(prog="deltatui")
    parser.add_argument(
        "--root",
        default=".",
        help="directory of projects to browse (default: .)",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="open this project's rollup directly (default: browse)",
    )
    parser.add_argument("--thread", default=None, help="named thread stream")
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=1.0,
        help="seconds between automatic reloads; 0 disables (default: 1.0)",
    )
    return parser.parse_args(argv)


def build_app(argv: list[str] | None = None) -> DeltaTuiApp:
    """The app the command line asks for."""
    args = parse_arguments(argv)
    return DeltaTuiApp(
        project_dir=None if args.project is None else Path(args.project),
        thread=args.thread,
        root=Path(args.root),
        refresh_interval=args.refresh_interval,
    )


def main(argv: list[str] | None = None) -> int:
    """Run the app until it is quit."""
    build_app(argv).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
