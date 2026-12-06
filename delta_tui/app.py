"""Textual app: the rollup screen and the ``deltatui`` entry point.

Read-only: nothing here writes, creates or deletes a file.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from textual.app import App, ComposeResult
from textual.coordinate import Coordinate
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header

from delta_tui import data

PHASE_NAMES = {1: "Implement", 2: "Retrospective"}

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


def _seconds(value: float | None) -> str:
    return "-" if value is None else "{:.0f}s".format(value)


def _restore_cursor(table: DataTable, prev: Coordinate | None) -> None:
    """Re-seat the table cursor at ``prev``, its row clamped to the table."""
    if prev is None or table.row_count == 0:
        return
    table.cursor_coordinate = Coordinate(
        min(prev.row, table.row_count - 1), prev.column
    )


class RollupScreen(Screen):
    """Per-milestone rollup table."""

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

    def compose(self) -> ComposeResult:
        yield Header()
        yield DataTable(id="rollup", cursor_type="none")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#rollup", DataTable)
        table.add_columns(*_COLUMNS)
        self._load()
        if self.refresh_interval > 0:
            self.set_interval(self.refresh_interval, self._load)

    def _load(self) -> None:
        table = self.query_one("#rollup", DataTable)
        table.clear()
        try:
            rollups = data.load_rollup(
                self.project_dir, self.thread, now=datetime.now(timezone.utc)
            )
        except OSError as exc:
            table.add_row("-", str(exc), "-", "-", "-", "-", "-", "-", "-", "-")
            return
        for rollup in rollups:
            table.add_row(
                str(rollup.index),
                rollup.status or rollup.activity or "(open)",
                "-"
                if rollup.duration_s is None
                else "{:.1f}s".format(rollup.duration_s),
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
            FeedScreen(
                self.project_dir, self.thread, refresh_interval=self.refresh_interval
            )
        )

    def action_back(self) -> None:
        self.app.pop_screen()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "back":
            return any(isinstance(s, SelectionScreen) for s in self.app.screen_stack)
        return True


def _feed_label(event: data.FollowEvent) -> str:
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
    return "stop"


class FeedScreen(Screen):
    """Chronological, append-only event feed."""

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
        self._failing: bool = False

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
            events = data.load_feed(self.project_dir, self.thread)
        except OSError as exc:
            if not self._failing:
                table.add_row("-", "-", str(exc))
                self._failing = True
        else:
            self._failing = False
            for event in events[self._seen :]:
                table.add_row(
                    event.ts.strftime("%H:%M:%S"),
                    f"M{event.milestone}" if event.milestone is not None else "-",
                    _feed_label(event),
                )
            self._seen = len(events)
        if at_bottom:
            table.scroll_end(animate=False)

    def action_refresh(self) -> None:
        self._load()


class SelectionScreen(Screen):
    """Project browser: one row per project under a workspace root."""

    BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]

    def __init__(self, root: Path, refresh_interval: float = 1.0) -> None:
        super().__init__()
        self.root = root
        self.refresh_interval = refresh_interval
        self._infos: dict[str, data.ProjectInfo] = {}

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
        self._infos = {}
        try:
            projects = data.list_projects(self.root)
        except OSError:
            table.add_row(f"(cannot list {self.root})", "-", "-")
        else:
            if not projects:
                table.add_row(f"(no projects under {self.root})", "-", "-")
            for info in projects:
                if info.latest_status:
                    status = info.latest_status
                elif info.milestones > 0:
                    status = "(open)"
                else:
                    status = "(none)"
                self._infos[info.name] = info
                table.add_row(
                    info.name, str(info.milestones), status, key=info.name
                )
        _restore_cursor(table, prev)

    def action_refresh(self) -> None:
        self._load()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value
        info = self._infos.get(key) if key is not None else None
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
            self.push_screen(
                RollupScreen(
                    self.project_dir,
                    self.thread,
                    refresh_interval=self.refresh_interval,
                )
            )
        else:
            self.push_screen(
                SelectionScreen(
                    self.root if self.root is not None else Path("."),
                    refresh_interval=self.refresh_interval,
                )
            )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="deltatui")
    parser.add_argument(
        "--project",
        default=None,
        help="open this project's rollup directly (default: browse)",
    )
    parser.add_argument("--thread", default=None, help="named thread stream")
    parser.add_argument(
        "--root",
        default=".",
        help="directory of projects to browse (default: .)",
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
    project_path = Path(args.project) if args.project is not None else None
    return DeltaTuiApp(
        project_dir=project_path,
        thread=args.thread,
        root=Path(args.root),
        refresh_interval=args.refresh_interval,
    )


def main(argv: list[str] | None = None) -> int:
    build_app(argv).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
