"""deltatui's Textual app: the project browser, the rollup screen and the CLI entry point (read-only)."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.coordinate import Coordinate
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header

from delta_tui.data import FollowEvent, ProjectInfo, list_projects, load_feed, load_rollup

COLUMNS = (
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


def _seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}s"


def _restore_cursor(table: DataTable, prev: Coordinate | None) -> None:
    """Re-seat ``table``'s cursor on ``prev``, its row clamped into the table."""
    if prev is None or table.row_count == 0:
        return
    row = max(0, min(prev.row, table.row_count - 1))
    table.cursor_coordinate = Coordinate(row, 0)


class _TimerPause:
    """Mixin: pause the screen's interval timer while another screen covers it."""

    _timer = None

    def on_screen_suspend(self, event: events.ScreenSuspend) -> None:
        if self._timer is not None:
            self._timer.pause()

    def on_screen_resume(self, event: events.ScreenResume) -> None:
        if self._timer is not None:
            self._timer.resume()


class RollupScreen(_TimerPause, Screen):
    """Inert summary table of one project's milestone rollups."""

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
        self.project_dir = Path(project_dir)
        self.thread = thread
        self.refresh_interval = refresh_interval

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="rollup", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#rollup", DataTable)
        for label in COLUMNS:
            table.add_column(label)
        self._load()
        if self.refresh_interval > 0:
            self._timer = self.set_interval(self.refresh_interval, self._load)

    def _load(self) -> None:
        table = self.query_one("#rollup", DataTable)
        table.clear()
        try:
            rollups = load_rollup(
                self.project_dir, self.thread, now=datetime.now(timezone.utc)
            )
        except OSError as exc:
            table.add_row("-", Text(str(exc)), "-", "-", "-", "-", "-", "-", "-", "-")
            return
        for rollup in rollups:
            status = rollup.status or rollup.activity or "(open)"
            duration = "-" if rollup.duration_s is None else f"{rollup.duration_s:.1f}s"
            table.add_row(
                str(rollup.index),
                status,
                duration,
                str(rollup.tool_calls),
                str(rollup.errors),
                _seconds(rollup.p1_llm_s),
                _seconds(rollup.p1_test_s),
                _seconds(rollup.p2_llm_s),
                _seconds(rollup.p2_test_s),
                _seconds(rollup.other_s),
            )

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
            return any(isinstance(s, SelectionScreen) for s in self.app.screen_stack)
        return True


class FeedScreen(_TimerPause, Screen):
    """Inert, append-only read-out of one project's chronological event feed."""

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
        self.project_dir = Path(project_dir)
        self.thread = thread
        self.refresh_interval = refresh_interval
        self._seen: int = 0
        self._failing: bool = False
        self._timer = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="feed", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#feed", DataTable)
        for label in ("Time", "M#", "Event"):
            table.add_column(label)
        self._load()
        if self.refresh_interval > 0:
            self._timer = self.set_interval(self.refresh_interval, self._load)

    @staticmethod
    def _event_cell(event: FollowEvent) -> str:
        if event.kind == "milestone_start":
            return "▶ START"
        if event.kind == "milestone_end":
            return f"◼ END ({event.label})"
        if event.kind == "tool":
            return f"✗ {event.label}" if event.is_error else f"· {event.label}"
        if event.kind == "write":
            return f"✎ {event.label}"
        if event.kind == "prompt":
            if event.phase in PHASE_NAMES:
                return f"↓ Phase {event.phase} · {PHASE_NAMES[event.phase]}"
            return f"↓ Phase {event.phase}"
        if event.kind == "stop":
            return "stop"
        return event.kind

    def _load(self) -> None:
        table = self.query_one("#feed", DataTable)
        at_end = table.is_vertical_scroll_end
        try:
            events_ = load_feed(self.project_dir, self.thread)
        except OSError as exc:
            if not self._failing:
                table.add_row("-", "-", Text(str(exc)))
                self._failing = True
        else:
            self._failing = False
            new = events_[self._seen :]
            self._seen = max(self._seen, len(events_))
            for event in new:
                table.add_row(
                    event.ts.strftime("%H:%M:%S"),
                    f"M{event.milestone}" if event.milestone is not None else "-",
                    self._event_cell(event),
                )
        if at_end:
            table.scroll_end(animate=False)

    def action_refresh(self) -> None:
        self._load()


class SelectionScreen(_TimerPause, Screen):
    """Browser over the projects under a root; selecting a row opens its rollup."""

    BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]

    def __init__(self, root: Path, refresh_interval: float = 1.0) -> None:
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
        for label in ("Project", "Milestones", "Status"):
            table.add_column(label)
        self._load()
        if self.refresh_interval > 0:
            self._timer = self.set_interval(self.refresh_interval, self._load)

    def _load(self) -> None:
        table = self.query_one("#projects", DataTable)
        prev = table.cursor_coordinate
        table.clear()
        self._projects = {}
        try:
            projects = list_projects(self.root)
        except OSError:
            table.add_row(Text(f"(cannot list {self.root})"), "-", "-")
            return
        if not projects:
            table.add_row(Text(f"(no projects under {self.root})"), "-", "-")
            return
        for info in projects:
            if info.latest_status:
                status_cell = info.latest_status
            elif info.milestones > 0:
                status_cell = "(open)"
            else:
                status_cell = "(none)"
            self._projects[info.name] = info
            table.add_row(info.name, str(info.milestones), status_cell, key=info.name)
        _restore_cursor(table, prev)

    def action_refresh(self) -> None:
        self._load()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        if key is None:
            return
        info = self._projects.get(key)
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
        refresh_interval: float = 1.0,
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
                    self.project_dir, self.thread, refresh_interval=self.refresh_interval
                )
            )
        else:
            self.push_screen(
                SelectionScreen(self.root, refresh_interval=self.refresh_interval)
            )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="deltatui")
    parser.add_argument(
        "--project",
        default=None,
        type=str,
        help="open this project's rollup directly (default: browse)",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="directory of projects to browse (default: .)",
    )
    parser.add_argument(
        "--refresh-interval",
        default=1.0,
        type=float,
        help="seconds between automatic reloads; 0 disables (default: 1.0)",
    )
    parser.add_argument("--thread", default=None, type=str, help="named thread stream")
    return parser.parse_args(argv)


def build_app(argv: list[str] | None = None) -> DeltaTuiApp:
    args = parse_arguments(argv)
    project_path = Path(args.project) if args.project is not None else None
    root_path = Path(args.root)
    return DeltaTuiApp(
        project_dir=project_path,
        thread=args.thread,
        root=root_path,
        refresh_interval=args.refresh_interval,
    )


def main(argv: list[str] | None = None) -> int:
    build_app(argv).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
