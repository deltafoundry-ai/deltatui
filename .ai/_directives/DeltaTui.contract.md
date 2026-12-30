# Strategic Directive: DeltaTui — Contract

## 1. Project Goal

Build `deltatui`: a **read-only terminal UI** that shows the state of Directive Loop builds. It
reads each build's event streams and its retrospective (§9) and shows three screens: a browser
of the builds under a root, a per-milestone rollup of one build, and a chronological feed of one build's events. It
re-reads on the `r` key and on a bounded interval poll. It never writes and never controls a
build.

## 2. Target Scope

A small Python package (`delta_tui/`) with two layers:

- **Data** (`data.py`) — read-only readers over a build's `.claude/` event streams and its
  `.ai/RETROSPECTIVE.md`: the
  per-milestone rollup (§4.1), build discovery under a root (§4.3) and the event feed (§4.5).
  Pure functions over parsed records; the only I/O is opening those files for reading.
- **App** (`app.py`) — a Textual application with three screens: `SelectionScreen` (§4.4),
  `RollupScreen` (§4.2) and `FeedScreen` (§4.6), refreshed per §4.7.

Out of scope: any drill-in analytical screen (sizing, carry, quality, diverge), any write or
build control, and pixel-snapshot tests (§6).

## 3. Implementation Strategy

A host-direct Python package (`delta_tui/`), tested with `pytest` on the host — no Docker. The
dependency direction is `app.py` → `data.py`; `data.py` is a pure, self-contained read layer and
is authored first so the app is built on a green, tested reader below it.

The test fixtures under `tests/fixtures/` (§8) come with the project template, in the framework's
stream format (§9). A milestone reads them and does not write, rename or regenerate them; the
values §7.1 asserts are those fixtures' values.

## 4. Bounding Box Constraints

### 4.1 The Read-Only Data Layer (`delta_tui/data.py`)

A pure, read-only reader over a project's `.claude/` event streams and its retrospective
(§4.1.3). It opens files
**for reading only** and never writes, creates, or mutates anything on disk.

#### 4.1.1 Data Models

Two frozen-in-shape dataclasses:

```python
@dataclass
class MilestoneWindow:
    index: int
    start: datetime
    end: datetime | None
    status: str
    duration_s: float | None

@dataclass
class MilestoneRollup:
    index: int
    status: str
    duration_s: float | None
    tool_calls: int
    errors: int
    phases: int
    phase1_s: float | None
    phase2_s: float | None
    p1_llm_s: float | None
    p1_test_s: float | None
    p2_llm_s: float | None
    p2_test_s: float | None
    other_s: float | None
    activity: str
    declarations: str = "-"
```

`MilestoneRollup` is the row shape the app renders; its fifteen fields (in this order)
are the observable contract the view depends on. `phases`, `phase1_s` and `phase2_s` are the
data layer's and are not rendered.

`@produces: DeltaTui/data.models`

#### 4.1.2 Readers

- `def read_jsonl(path: Path) -> list[dict]` — reads a JSONL file as UTF-8 and returns the
  parsed records that are JSON objects. A byte that does not decode as UTF-8 is replaced
  (`errors="replace"`), never raised: its line is then kept or skipped by the rules below.
  A missing file returns `[]` (not an error); any other `OSError` (a directory in the file's place, a denied read) propagates. A line that
  fails to parse as JSON (one nested too deeply to parse included: no `RecursionError`
  escapes), or parses to anything but an object, is skipped, not raised. The module's one
  `open(`, read-only, is in a private helper that this reader and `read_declarations` (§4.1.3) both call.
- `def resolve_event_sources(project_dir: Path, thread: str | None = None) -> tuple[Path, Path]`
  — returns `(lifecycle_path, cli_events_path)`, in that order, under `project_dir / ".claude"`.
  `cli_events_path` is `claude_code_events.jsonl`. `lifecycle_path` is
  `<thread>.jsonl` when `thread` is given, else the **most-recently-modified**
  entry matching `*.jsonl` that is not `claude_code_events.jsonl` (a directory so named is a
  candidate too, and `read_jsonl` then raises on it). Raises `FileNotFoundError`, with exactly
  these messages: `.claude directory not found: <claude_dir>` when `project_dir / ".claude"` is not a
  directory (absent, or a regular file); `Lifecycle file not found: <lifecycle_path>` when a given `thread`'s file does not
  exist; `No lifecycle candidate found in <claude_dir>` when `thread` is `None` and no
  candidate exists. Each `<…>` is the path's `str()`.
- `def milestone_windows(lifecycle: list[dict]) -> list[MilestoneWindow]` — pairs
  `MILESTONE_START` / `MILESTONE_END` records into windows, reading the records in file
  order. Each `MILESTONE_START` first ends every window still open: that milestone was
  interrupted (the Foreman writes no `END` for a killed milestone), so its window ends at this
  `START`'s timestamp, with `status="interrupted"` and `duration_s=None`. A `MILESTONE_END`
  closes the open window of its `milestone_index`, which takes the `END`'s `status` when that is
  a `str` (any other `status`, a missing one included, gives `""`), and its
  `duration_seconds` as a `float` when that is an `int` or a `float` (not a `bool`) that has
  one, else `duration_s=None` (an `int` too large for a `float`, such as `10**400`, included: no
  `OverflowError` escapes); an `END` with no open window for its index (one already interrupted
  included) is discarded. A window still open after the last record is open (`end=None`,
  `status=""`, `duration_s=None`). So windows never overlap: an interrupted window's end is the
  next window's start. Records with no `timestamp` or no `milestone_index` are skipped. The
  returned list is sorted by `start`.
- `def prompt_phase(event: dict) -> int | None` — the Foreman phase a hook record names: `N`
  when its `prompt` (§9) is a `str` that does not begin `NOTICE_PREFIX = "<task-notification>"`
  and contains `This invocation is Phase <N>`, `<N>` one or more decimal digits
  (`PHASE_SENTENCE = re.compile(r"This invocation is Phase (\d+)")`), else `None`. A
  background-task notice is never a phase, even when its text quotes the sentence. A prompt
  typed into a session, or a record with no `prompt`, names no phase either.
- `def build_rollup(lifecycle: list[dict], cli_events: list[dict], now: datetime | None = None,
  declarations: dict[int, str] | None = None) -> list[MilestoneRollup]` — one `MilestoneRollup` per window (in window order). For each window it counts,
  over the CLI events whose `timestamp` falls within `[window.start, window.end]`
  (or `>= window.start` when the window is open): `tool_calls` (`type ==
  "tool_use"`), `errors` (`type == "tool_result"` with a truthy `is_error`, §9, plus each
  `tool_use` with a `str` `tool_use_id` that no `tool_result` in the window answers and that has a
  **later record** in its session: a record of the same `session_id` in the window whose
  timestamp is later than the call's (an equal timestamp is not later, whatever the order in the
  file). Such a call ended without a result, as one the shell guard
  refused does. A call that is its session's latest record may still be running and is no
  error, and a call with no `session_id` (absent, or not a `str`) has no session, so it is never
  such an error), and
  `phases` (the number of distinct `prompt_phase` values among the window's
  `type == "user_prompt_submit"` records: a prompt whose `prompt_phase` is `None` counts toward
  none, and a phase prompted twice, as when the Foreman retries it in a new session, counts
  once). `status` and `duration_s` come from
  the window. A CLI event whose `foreman_session` is the JSON value `false` (§9) is not the
  build's activity and is counted in no row. A missing key, or any other value, is unknown and
  counted as before, so a build started before the framework wrote the key reads unchanged.
- **The phase times.** `build_rollup` also fills `phase1_s`, `phase2_s` and the five rendered
  times from the same events of its window (a `foreman_session` `false` record excluded, as
  above). All are wall-clock seconds between record timestamps, computed as `timedelta`s and
  converted with `total_seconds()` once: the four parts are summed as `timedelta`s, and
  `other_s` is `duration_s` minus that one sum, never a chain of float subtractions, so the
  parts add up exactly.
  - A **phase session** is a `session_id` (a `str`, §9) whose earliest `user_prompt_submit` in
    the window with a `prompt_phase` names its phase. Its **span** runs from that prompt's
    timestamp to the timestamp of the session's latest record in the window, of any `type`: a
    finished phase ends at its last `stop`, a background-task notice's turn after a `stop`
    extends it, and a phase still running ends at its latest record (or at `now`, below). A
    phase prompt with no `session_id` opens no span.
  - `phase1_s` / `phase2_s` — the length of the union of the spans of that phase's sessions (a
    retried phase has several), or `None` when no session names that phase.
  - **Each phase's split** covers the `tool_use` records of that phase's sessions, Phase 1's and
    Phase 2's alike. A call's interval starts at its `tool_use`'s timestamp. A call with a result (a
    `tool_result` in the window with the same `tool_use_id`) ends at its first result. A call
    with no result ends at its session's next record (the first record of that `session_id`
    with a later timestamp, of any `type`). A call with no result and no next record is still
    running, and ends at its session's span end. The interval is clipped to its session's span. A **test
    run** is a call whose `tool_name` is `"Bash"` and whose `tool_input` (an object) holds a
    `command` string that `TEST_COMMAND = re.compile(r"\bpytest\b(?![.-])")` matches (so
    `cat pytest.ini` and `pip install pytest-timeout` are not). Intervals are merged, never
    summed: `pN_test_s` is the length of the union of the phase's test runs' intervals, and
    `pN_llm_s` is `phaseN_s` minus the length of the union of all its calls' intervals: the
    session time spent in no tool call.
  - A phase's split (both parts) is `None` when its `phaseN_s` is `None`, or when any
    `tool_use` of that phase's sessions lacks a `str` `tool_use_id`. Calls are never paired by
    order.
  - `other_s` is `duration_s` minus the four parts, a phase with no session adding nothing: the
    phases' non-test tool time, the window's time outside every phase span, and any phase
    other than 1 and 2. So a row's `p1_llm_s + p1_test_s + p2_llm_s + p2_test_s + other_s`
    equals its `duration_s`. `other_s` is `None` when `duration_s` is `None`, or when a phase
    that has a session has its split `None`. It is negative when a Phase-1 and a Phase-2 session
    overlap for longer than the window's other time (two Foremen on one build): the parts then
    add up to more than the duration, and the remainder is shown as it is, never clamped to `0`.
- **The open row on the clock (`now`).** `now` is an aware `datetime`. With `now=None` every
  value is as read above, and `activity` is `""`. With `now` given, only the open window (the
  one whose `end` is `None`) changes; every other row equals its `now=None` row.
  - **Stale.** When `now` is more than `STALE_AFTER_S = 600.0` seconds past the latest of the
    window's `start` and its records' timestamps, the row equals its `now=None` row except
    `activity == "(stale)"`: a Foreman that died leaves its window open, and the row stops
    counting.
  - **Live.** Otherwise `duration_s` is `now − start` (`now` taken no earlier than that latest
    timestamp), and only the session holding the window's latest record (among equal timestamps,
    the last in the file) runs to `now`, unless that record is a `stop`: its span ends at `now`,
    and a call of its with no result and no later record runs to `now`. Every other session's
    span ends at its own latest record. Between a phase's `stop`
    and the next phase prompt no span grows, so the time lands in `other_s`.
  - **`activity`** names the cell that grows, from the window's latest record: `"P<N> LLM"`
    when that record belongs to a session of phase 1 or 2 and is neither a `stop` nor a
    `tool_use`; `"P<N> Test"` when it is a `tool_use` of such a session that is a test run;
    and `"Other"` otherwise (a non-test call, a `stop`, a session of no phase or of another
    phase, or no record).
- `def load_rollup(project_dir: Path, thread: str | None = None, now: datetime | None = None)
  -> list[MilestoneRollup]` — the single read-only entry the app calls: resolves the two
  sources, reads both JSONL files, and returns
  `build_rollup(lifecycle, cli_events, now, read_declarations(project_dir))`. This is the "pull the workflow
  data" operation the manual refresh invokes.

Timestamps are parsed permissively: a trailing `Z` is treated as `+00:00`, and a
naive datetime is assumed UTC. An explicit offset is kept, so a timestamp is the instant it
names (`12:00:30+02:00` is `10:00:30Z`). A `timestamp` that does not parse counts as absent: the record
is skipped, and a CLI event with one falls in no window.

`@produces: DeltaTui/data.readers`

#### 4.1.3 The Declarations

How many declarations the coding agent wrote in each milestone's retrospective entry (§9).

- `def read_declarations(project_dir: Path) -> dict[int, str]` — reads
  `project_dir / ".ai" / "RETROSPECTIVE.md"`, decoded as `read_jsonl` decodes, and returns one
  item per milestone index that has an entry:
  - An **entry** starts at a line `ENTRY_HEADING = re.compile(r"^## Milestone (\d+) - ")` matches,
    and ends at the next line starting `## `, whatever that heading says. Entries are newest
    first: when an index has several, only the topmost is read.
  - Its **section** starts at a line
    `SPEC_GAPS_HEADING = re.compile(r"^### Assumptions & Spec Gaps(?:\s*\([^()]*\))*\s*$")`
    matches, and ends at the entry's next line starting `### `, or with the entry.
  - The value is the number of the section's lines that
    `DECLARATION = re.compile(r"^-\s+\*\*What I did:\*\*")` matches, as a `str` (`"0"` when there
    is none; the `\s+` matters, since coding agents write three spaces after the `-`). It is
    `"?"` when the entry has no such section.
  - A file that is missing or cannot be read (any `OSError`) gives `{}`: it never raises, so a
    retrospective never degrades a rollup or a browser row.
- **The row's `declarations`.** `build_rollup` gives a row `declarations[index]` only when its
  window is the last of its `index` and has ended (`end` is not `None`). Every other row reads
  `"-"`: an index with no item, a running milestone (stale or not: its entry may be half
  written), a window whose milestone was started again, and every row when `declarations` is
  `None`.

`@produces: DeltaTui/data.declarations`

### 4.2 The Rollup App (`delta_tui/app.py`)

A Textual application. This section is its first screen and its entry point; §4.4 and §4.6
add the other two.

#### 4.2.1 The Rollup Screen

`RollupScreen(Screen)`:

- `BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]`.
- `__init__(self, project_dir: Path, thread: str | None = None)` — stores both.
- `compose()` yields a `Header`, a `DataTable` (`id="rollup"`, **`cursor_type="none"`**),
  and a `Footer`. The rollup is a read-only summary with no per-row action, so it MUST
  NOT show a select-cursor (§4.7 cursor-affordance criterion).
- `on_mount()` adds the columns `M#`, `Status`, `Duration`, `Tools`, `Errors`, `Decl`, `P1 LLM`,
  `P1 Test`, `P2 LLM`, `P2 Test`, `Other` to the table, then calls `_load`. `Decl` is the
  milestone's declarations (§4.1.3). `LLM` is session
  time in no tool call: the model's turns and Claude Code's own work, not a billed quantity.
- `def _load(self)` — clears the table, calls
  `load_rollup(project_dir, thread, now=datetime.now(timezone.utc))`, adds one row per
  `MilestoneRollup` (a redraw; no cursor to preserve), and puts the view back where it was, on
  both axes: `clear()` sends it to the top left, so a rollup larger than the terminal could not
  be read under the poll (§4.7). Before the clear, `_load` captures `table.scroll_target_x` and
  `table.scroll_target_y` (where the view is, or where an animated scroll is taking it); after
  the rows are added, the error row included, it calls
  `table.scroll_to(x, y, animate=False, immediate=True)`. Textual clamps the position when there
  are fewer rows. The status cell is `status`, or
  for an open window (empty `status`) its `activity` (`P1 LLM`, `P1 Test`, `P2 LLM`,
  `P2 Test`, `Other` or `(stale)`), or `(open)` when `activity` is `""` too, as a `Text`: every
  cell whose text is read from a build (a stream field, a path, a project's name) is a `Text`, on
  every screen, for the reason the error row below gives. A `None`
  `duration_s` renders `-`, and a set one `"{:.1f}s"`, an open window's included. `Decl` renders
  `declarations` as it is. The last
  five cells render `p1_llm_s`, `p1_test_s`, `p2_llm_s`, `p2_test_s` and `other_s`: `None` as
  `-`, a value as `"{:.0f}s"`. If
  `load_rollup` raises `OSError` (`FileNotFoundError` included), the table shows a single
  explanatory row and returns without crashing the app. That row
  has this **exact** eleven-cell layout: `M# = "-"`, `Status = Text(str(exc))` (the
  exception message, as a `rich.text.Text`), and each of the remaining nine cells `= "-"` — i.e.
  `table.add_row("-", Text(str(exc)), "-", "-", "-", "-", "-", "-", "-", "-", "-")`.
  The exception message occupies the `Status` column; no other column carries it. It is a `Text`
  because Textual parses a plain `str` cell as markup, and a path holding a closing tag (`[/x]`)
  would crash the render: as a `Text` it shows as written, and its `str()` is the message.
  `rich` comes with `textual`, so this adds no dependency (§5.4).
- `def action_refresh(self)` — re-reads by calling `_load` again. The manual `r`
  keypress is always a force-refresh; §4.7 (M4) adds an optional bounded interval
  poll that shares this same `_load` read path.

`@produces: DeltaTui/app.rollup_screen`

#### 4.2.2 App and Entry Point

- `DeltaTuiApp(App)` — `TITLE = "Delta TUI"`; `__init__(self, project_dir: Path,
  thread: str | None = None, **kwargs)`; `on_mount` pushes a single
  `RollupScreen(project_dir, thread)`.
- `def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace` — a parser whose
  `prog` is `"deltatui"`, with `--project <path>` (default `"."`) and `--thread <name>` (optional), with the help texts
  `open this project's rollup directly (default: browse)` and `named thread stream`.
- `def build_app(argv: list[str] | None = None) -> DeltaTuiApp` — parses args and
  constructs the app with `Path(project)`, as given, and `thread`.
- `def main(argv: list[str] | None = None) -> int` — `build_app(argv).run()`, then
  `return 0`. It is a **sync** `main` (its body awaits nothing — `App.run()` is
  blocking), paired with `if __name__ == "__main__": sys.exit(main())`.

`@produces: DeltaTui/app.entry`

### 4.3 Project Discovery (`delta_tui/data.py`)

Extends the read-only data layer with build-workspace discovery — still read-only,
still with §4.1's readers alone for file contact.

```python
@dataclass
class ProjectInfo:
    name: str            # the project subdirectory name
    path: Path           # the project directory
    milestones: int      # number of milestone windows found (0 if none/unreadable)
    latest_status: str   # status of the newest window; "" if open or none
    modified: float      # mtime of the newest .claude/*.jsonl — the sort key
```

- `def list_projects(root: Path) -> list[ProjectInfo]` — one `ProjectInfo` per
  immediate subdirectory of `root` that contains a `.claude/` directory, sorted by
  `modified` **descending** (most-recently-active first), ties by `name` ascending. For each project it reads
  the rollup (`load_rollup(path)`, `thread=None`) to fill `milestones` (row count)
  and `latest_status` (the `status` of the last window, `""` when that window is open
  or there are no windows). `modified` is `0.0` when the `.claude/` holds no `*.jsonl`, so
  such a project sorts last. A subdirectory without `.claude/` is skipped (not raised), and so
  is one that cannot be checked for a `.claude/` (its `stat` fails): the others still list. Any
  `OSError` while reading one project (`FileNotFoundError` included, and a `stat` that fails)
  degrades that project only, to `milestones=0`, `latest_status=""`: the other projects still
  list. A plain file in `root` is not a project. `root` is read only; a `root` that cannot be listed raises its `OSError`.

`@produces: DeltaTui/data.discovery`

### 4.4 The Selection Screen (`delta_tui/app.py`)

`SelectionScreen(Screen)` — the top-level project browser (the new default view):

- `BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit")]`.
- `__init__(self, root: Path, refresh_interval: float = 1.0)` — stores both.
- `compose()` yields `Header`, a `DataTable` (`id="projects"`, **`cursor_type="row"`**),
  `Footer`. The row cursor is present BECAUSE selecting a row drills into that project
  (`on_data_table_row_selected` below) — an actionable cursor, per the §4.7 criterion.
- `on_mount()` adds columns `Project`, `Milestones`, `Status`, calls `_load`, and calls
  `self.set_interval(self.refresh_interval, self._load)` **iff `self.refresh_interval > 0`**
  (§4.7). This is the browser's one timer.
- `def _restore_cursor(table: DataTable, prev: Coordinate | None, key: str | None = None) -> None`
  — a module-level helper: when `key` is the key of a row the table holds, re-seats the cursor
  on that row; otherwise at `prev`, its row clamped into the table's rows. A `None` `prev` or
  an empty table leaves the cursor as it is. It moves the cursor and never the view: Textual's
  watcher on `cursor_coordinate` scrolls the view to the cursor after the next refresh, so the
  cursor is set with `table.set_reactive(DataTable.cursor_coordinate, …)`, which runs no watcher,
  and then `table.refresh()`.
- `def _load(self)` — captures `table.cursor_coordinate` and the key of the row under it (that
  project's `name`; `None` for a row with no key, or no row), clears the table, calls `list_projects(root)`,
  adds one row per `ProjectInfo` (`Text(name)`, `str(milestones)`, and the status cell, a `Text`: `latest_status`
  when set, `(open)` when it is `""` and `milestones > 0` (the newest window is still open, so
  the build is running), `(none)` when there are no windows)
  keyed on the project `name`, and re-seats the cursor with `_restore_cursor(table, prev, key)`:
  on the same project wherever the new order puts it, or, when that project is gone, at its old
  row, clamped (§4.7 cursor preservation — this is what keeps the browser navigable under the
  interval poll). It also keeps the view's scroll position on both axes, as the rollup does
  (§4.2.1): `scroll_target_x` / `scroll_target_y` captured before the clear, and
  `table.scroll_to(x, y, animate=False, immediate=True)` after the cursor is re-seated. `clear()`
  moves the cursor to `(0, 0)` itself, so the cursor is set there first, with no watcher, or the
  view is pulled to it. One exception: when the cursor's row was in view before the reload, `y`
  changes by as little as keeps its new row in view, below the column labels; when it was out of
  view (the view scrolled away with the mouse), the view stays where it was. An empty root shows one row
  `(Text(f"(no projects under {self.root})"), "-", "-")`: the root's `str()`, never the text
  `<root>`. If `list_projects` raises `OSError`, the one row is
  `(Text(f"(cannot list {self.root})"), "-", "-")`, never the empty-root row. Each message cell is
  a `Text`, for the reason §4.2.1 gives.
- `def action_refresh(self)` — re-reads via `_load`.
- `def on_data_table_row_selected(self, event)` — resolves the selected
  `ProjectInfo` by row key and `self.app.push_screen(RollupScreen(info.path,
  refresh_interval=self.refresh_interval))`. A row with no key (the empty-root or cannot-list
  row) selects nothing: the handler returns and no screen is pushed.

App-entry changes (extend §4.2.2):
- `parse_arguments` gains `--root <path>` (default `"."`, a string like `--project`'s;
  `build_app` wraps it in `Path`; help `directory of projects to browse (default: .)`) and
  `--refresh-interval <float>` (default `1.0`; `0` disables the interval, §4.7; help
  `seconds between automatic reloads; 0 disables (default: 1.0)`), and changes the `--project` default from
  `"."` to **`None`** (so "not given" is detectable).
- `DeltaTuiApp.__init__(self, project_dir: Path | None = None, thread: str | None = None,
  root: Path | None = None, refresh_interval: float = 1.0, **kwargs)`: `**kwargs` still passes
  to `App.__init__`. `on_mount` pushes `RollupScreen(project_dir, thread, refresh_interval=…)` when `project_dir`
  is set, else `SelectionScreen(root, refresh_interval=…)`.
- `RollupScreen.__init__` (§4.2.1) gains `refresh_interval: float = 1.0` and stores it:
  `__init__(self, project_dir: Path, thread: str | None = None, refresh_interval: float = 1.0)`.
  `project_dir` stays a required `Path`; only `DeltaTuiApp`'s is optional.
- `RollupScreen` gains `("escape", "back", "Back")`, whose `action_back` pops it back to the
  browser. Its `check_action` returns `False` for `back` unless a `SelectionScreen` is on the
  app's screen stack, and `True` for every other action. In project mode there is no browser to return to, so the binding is hidden
  from the footer and `escape` does nothing.
- `build_app`: `--project X` → project mode (open on `RollupScreen`); no `--project`
  → browser mode (open on `SelectionScreen(root)`). Both modes pass `refresh_interval`.
  `main` stays sync (§5.3).

`@produces: DeltaTui/app.selection_screen`

### 4.5 The Feed Data (`delta_tui/data.py`)

The feed readers (still read-only).

```python
@dataclass                 # a plain dataclass, not frozen: its fields can be assigned
class FollowEvent:
    kind: str            # "milestone_start"|"milestone_end"|"tool"|"write"|"prompt"|"stop"
    ts: datetime
    milestone: int | None
    label: str = ""
    phase: int | None = None
    is_error: bool = False
```

- `def attribute_milestone(ts: datetime, windows: list[MilestoneWindow]) -> int | None`
  — the `index` of the first window, in start order, with `start <= ts <= end` (an open
  window has no end), else `None`.
- `def build_feed(lifecycle: list[dict], cli_events: list[dict]) -> list[FollowEvent]`
  — the chronological merge: `MILESTONE_START`/`END` → `milestone_start`/`milestone_end`,
  whose `milestone` is the record's own `milestone_index` (the END's `label` is its `status`
  when that is a `str`, else `""`, as §4.1.2 reads it; a record §4.1.2 skips is skipped here
  too); every CLI event's `milestone` is
  `attribute_milestone(ts, windows)`. CLI `tool_use` → `tool` (`label` = the record's
  `tool_name`, `""` when that is absent or not a `str`, §9); `tool_result` with a truthy `is_error` → `tool` with `is_error=True`
  and `label` = its `tool_name` (a **successful** `tool_result` emits no `tool` — its
  `tool_use` already ticked); the earliest `tool_result` answering (same `str` `tool_use_id`)
  a `tool_use` whose `writes` (§9) is a list holding at least one `str` path with a non-empty
  basename → `write` at the result's `ts`, after that result's own `tool` event when it has one,
  with `label` = the non-empty basenames (`Path(p).name`, the last path component) of those
  `str` paths, in list order, joined by `", "`. A path whose basename is empty (`""`, `"/"`)
  names nothing, and a list with no other path emits no `write`. A call
  no result answers emits no `write`, whatever its `writes` lists: it never ran;
  `user_prompt_submit` → `prompt` with `phase = prompt_phase(record)` (§4.1.2) when that is
  not `None`; a `user_prompt_submit` whose `prompt_phase` is `None` emits NOTHING. `stop` →
  `stop` for the phase's end: each phase prompt with a `session_id` (§9) gets ONE `stop`, the
  first `stop` of that same `session_id` after it, and every other `stop` with a `session_id`
  emits NOTHING (the end of a background-task notice's turn, or a stop in a session with no
  phase prompt). A `stop` with no `session_id` emits `stop`. CLI records are taken in `ts` order,
  file order among equal `ts`. Sorted by `ts`. A CLI event `build_rollup` leaves out for its
  `foreman_session` (§4.1.2) emits no event here.
- `def load_feed(project_dir: Path, thread: str | None = None) -> list[FollowEvent]`
  — the read-only entry: resolve sources, read both JSONL, return `build_feed(...)`.

`@produces: DeltaTui/data.feed`

### 4.6 The Feed Screen (`delta_tui/app.py`)

`FeedScreen(Screen)` — the chronological event view for one build:

- `BINDINGS = [("r", "refresh", "Refresh"), ("q", "app.quit", "Quit"),
  ("escape", "app.pop_screen", "Back")]`.
- `__init__(self, project_dir: Path, thread: str | None = None,
  refresh_interval: float = 1.0)`; a private `self._seen = 0` cursor.
- `compose()` yields `Header`, a `DataTable` (`id="feed"`, **`cursor_type="none"`**, columns
  `Time`, `M#`, `Event`), `Footer`.
- `on_mount()` adds the columns, calls `_load`, and wires the interval per §4.7.
- `def _load(self)` — calls `load_feed(project_dir, thread)` and **appends only the
  events past `self._seen`** (incremental — it does NOT `clear()` the table),
  advancing `self._seen` to the new length when that is greater: `_seen` never decreases, so a
  stream that shrinks and then regrows appends only the events past the longest it has been,
  and no row twice. Each appended row renders `ts` as
  `HH:MM:SS` in the host's local time zone, `event.ts.astimezone()`, whatever offset the record
  carries (with the host at `+05:30`, `2026-01-01T12:00:05+02:00` renders `15:30:05`), the milestone (`M{n}` or `-`), and a per-kind label (`▶ START` /
  `◼ END (<status>)` / `· <tool>` / `✗ <tool>` when `is_error` / `✎ <label>` for a `write` /
  `↓ Phase n · <name>` / `stop`), where `<name>` is `PHASE_NAMES[n]`, a module constant
  `PHASE_NAMES = {1: "Implement", 2: "Retrospective"}`; a prompt whose `n` it does not name
  reads `↓ Phase n`. The `Event` cell is a `Text`, whatever the kind (§4.2.1): a status, a tool
  name or a file name shows as written. An `OSError` (`FileNotFoundError` included) appends one explanatory row,
  `("-", "-", Text(str(exc)))` (a `Text`, for the reason §4.2.1 gives), and appends nothing more.
  That row is appended ONCE per run of failing loads: while loads keep failing, no further
  row is appended; a successful load ends the run (it appends the events past `_seen`), and
  the next failure appends one row again. Because the feed is append-only, refresh never rebuilds it and never
  loses scroll position.
- **The feed follows its bottom.** `_load` reads `table.is_vertical_scroll_end` before it
  appends, and, when that was true, calls `table.scroll_end(animate=False)` after, on a failed
  load as on a successful one, so an error row at the bottom is followed too. So the feed
  opens on its newest row and keeps the newest row in view while the view is at the bottom. Once
  the view is scrolled up, an append does NOT move it; scrolled back to the bottom, it follows
  again.
- `def action_refresh(self)` — re-reads via `_load` (appends new events only).
- `RollupScreen` gains `("f", "feed", "Feed")` whose `action_feed` pushes
  `FeedScreen(self.project_dir, self.thread, refresh_interval=self.refresh_interval)`. It goes
  before `escape`, so `RollupScreen.BINDINGS` is `r`, `q`, `f`, `escape`, in that order (the
  footer's order).

`@produces: DeltaTui/app.feed_screen`

### 4.7 The Auto-Refresh Model (`delta_tui/app.py`)

Refresh is read-only re-reading on TWO triggers: the manual `r` keypress (always),
and an optional bounded interval poll. There is NO filesystem-watch and NO new
runtime dependency — the poll is Textual's core `set_interval` (§5.4).

- `--refresh-interval` (§4.4) sets the interval: `0` disables it, leaving manual `r` only.
  Every screen, `FeedScreen` included, takes it as `refresh_interval`.
- `RollupScreen` and `FeedScreen`, in `on_mount`, call
  `self.set_interval(self.refresh_interval, self._load)` **iff
  `self.refresh_interval > 0`**; `SelectionScreen` already makes the same call (§4.4). Each
  screen schedules exactly one such timer. The callback is the same `_load` the `r` action
  calls — interval and keypress share one read path.
- **A screen's timer runs only while that screen is active.** Each screen keeps the `Timer`
  that `set_interval` returns. When another screen is pushed over it (Textual's
  `ScreenSuspend`), it calls `timer.pause()`; when it is the active screen again
  (`ScreenResume`), `timer.resume()`. So the browser re-reads no build under a rollup or a feed,
  and a rollup does not re-read under its feed. A screen with no timer (`refresh_interval` `0`)
  does nothing on either event.
- **Cursor-affordance criterion (a standing rule for this read-only TUI profile):** a
  `DataTable` may display a select-cursor ONLY if that cursor is tied to an action.
  A screen whose rows are actionable keeps its cursor; a screen whose rows are inert
  read-out sets `cursor_type="none"`. A visible cursor with no bound action is a
  usability bug — it advertises a drill-in that does not exist. Concretely:
    - `SelectionScreen` (`#projects`) — rows ARE actionable (`on_data_table_row_selected`
      drills into the project), so `cursor_type="row"`. Because its `_load` clear+rebuilds
      under the interval poll, it **MUST preserve the cursor across the rebuild**: capture
      `table.cursor_coordinate` and the project under it before `clear()`, and after re-adding
      rows re-seat it on that project, or, when that project is gone, at its old row clamped
      into the new row range (§4.4's `_restore_cursor(table, prev, key)`). Without this
      the poll snaps the cursor to row 0 every tick and only the first project is selectable.
      The view keeps its scroll position too, and is never pulled back to the cursor (§4.4).
    - `RollupScreen` (`#rollup`) — rows are an inert milestone summary (no per-row action),
      so `cursor_type="none"`; its `_load` clears and rebuilds with no cursor to keep, but it
      keeps the view's scroll position (§4.2.1).
    - `FeedScreen` (`#feed`) — rows are an inert read-out of events (no per-row action), so
      `cursor_type="none"`; the arrow keys, `pageup` and `pagedown` scroll it. It is append-only
      and never `clear()`s, and it follows its bottom (§4.6).
- `main` stays **sync** (§5.3): `set_interval` schedules on the event loop that
  `App.run()` already drives — no `await` in our code, no thread (no `threading`, (51)).

`@produces: DeltaTui/app.auto_refresh`

## 5. Core Requirements (Detail)

### 5.1 Read-only: the data layer never writes

`data.py`'s only filesystem contact is `read_jsonl` and `read_declarations` opening files for
reading. No
function in the module writes, creates, deletes, or mutates any path: its source holds one
`open(` and no write call (§7.1 (63)). Running the
app against a project leaves that project's files byte-for-byte unchanged, each with its
`st_mtime_ns` (§7.1 asserts both).

### 5.2 Refresh model: read-only re-reads, manual + bounded interval, no fs-watch

Refresh is read-only re-reading (never a write) on two triggers: the manual `r`
keypress — always available on every screen — and, when `--refresh-interval > 0`
(default 1.0s), a bounded interval poll via core `set_interval` (§4.7). Both call the
same `_load`. There is NO filesystem-watch / inotify streaming and NO background
thread. The manual `r` baseline shipped with the rollup screen (§4.2.1); the interval
poll (§4.7) generalizes it across all screens. `--refresh-interval 0` reduces the app
to manual-only — the manual path is a strict subset of the interval path, never a
separate mechanism.

### 5.3 Canonical CLI signature — sync `main`

`parse_arguments(argv: list[str] | None = None)` and `main(argv: list[str] | None =
None) -> int`. `main` is **sync** (`sys.exit(main())`), because its body only calls
the blocking `App.run()` and awaits nothing — `set_interval` (§4.7) schedules on the
loop `App.run()` already drives, so it adds no `await` in our code. `async def main`
+ `asyncio.run` would be gratuitous ceremony here.

### 5.4 Dependency profile: `textual` only (no refresh/stream deps)

The sole runtime dependency is `textual` (its `set_interval`, `DataTable`, screens,
and `run_test` pilot). Liveness MUST NOT add a filesystem-watch library (`watchdog`,
`inotify`), an async-IO stack, or any other runtime dependency — interval polling is
core Textual. Dev-only deps are `pytest`, `pytest-asyncio`, and `pytest-timeout`.

## 6. Anti-Patterns (binary proscriptions)

- Do NOT write, create, or mutate any file — every reader and every screen is
  strictly read-only (§5.1).
- Do NOT add a filesystem-watch / inotify / `watchdog` refresh, an async-IO stack, or
  any new runtime dependency for liveness. The only two refresh mechanisms are the
  manual `r` action and core Textual `set_interval` (§4.7, §5.4).
- Do NOT clear-and-rebuild the FEED table on refresh — the feed is append-only; append
  only events past the `_seen` cursor so scroll position survives (§4.6). (The summary
  tables — projects, rollup — MAY rebuild: the browser keeps its cursor and its scroll
  position (§4.4), and the rollup its scroll position (§4.2.1).)
- Do NOT reconstruct in the app a value `data.py` already returns (rollup fields,
  status, duration, feed labels) — render what the dataclasses carry.
- Do NOT let a missing `.claude` directory, or a stream that is missing or cannot be read,
  crash ANY screen — each degrades to a single explanatory row.
- Do NOT declare `async def main` — the body awaits nothing; `set_interval` schedules
  on the running loop (§5.3).
- Do NOT add a pixel-snapshot milestone or snapshot test (`pytest-textual-snapshot` or
  similar). Behaviour is tested with headless `run_test` pilots (§7.1).

## 7. Acceptance Criteria

### 7.1 Automated Verification

- `pytest` completes with 0 failures and no timeouts, collecting a **non-zero**
  number of tests (a zero-collection run is a FAIL).
- A test reads nothing outside `tests/`, `delta_tui/` and its own `tmp_path`: no test reads
  `scaffold/` or any other path of the repository.
- **Data layer** (against the committed fixture
  `tests/fixtures/sample_run/`, a project dir with a `.claude/` holding a
  lifecycle JSONL and `claude_code_events.jsonl`, both in the framework's field names, §9):
  (53) `milestone_windows` pairs starts/ends correctly and yields an open window
       (`end is None`) for the last start, with no matching end. REQUIRED, by property, on
       synthetic records: `START 1`, `START 2`, a `tool_use` between them and one inside window 2,
       `END 2` (no `END 1`) give window 1 ending at `START 2`'s timestamp with status
       `"interrupted"`; `build_rollup` counts one tool call in each row (`tool_calls` `[1, 1]`)
       (`build_feed`'s attribution is (36)). The window and the rollup count hold the same way when the
       later `START` has the same index (a resumed milestone). REQUIRED, by property: `START 2` at
       60 s, `END 2` at 70, `START 1` at 0 and `END 1` at 10, in that file order, give windows
       whose indexes are `[1, 2]`: the list is sorted by `start`, not left in file order.
  (54) Another session's records (§9 `foreman_session`). REQUIRED, by property, on synthetic records
       in one window: a `tool_use` marked `foreman_session: true`, then, in its session and marked
       `false`, a second `tool_use` and the error `tool_result` that answers it, and a Phase-1
       prompt (a `user_prompt_submit` whose `prompt` names Phase 1, in session `x`) marked `false`,
       give that row `tool_calls == 1`, `errors == 0` (the `true` call has no later record in its
       session once the `false` ones are dropped), `phases == 0` and `phase1_s` `None`.
       REQUIRED, by property: the same records with the key removed from every one give
       `tool_calls == 2`, `errors == 2` (the error result, and the `true` call, which the second
       call follows with no result of its own), `phases == 1` and `phase1_s == 0.0`.
       REQUIRED, by property: three `tool_use`s whose `foreman_session` is `null`, `0` and the
       string `"false"` give `tool_calls == 3`: only the JSON `false` filters.
  (55) **The window's edges and what it counts (§4.1.2)** — REQUIRED, by property, each on its own
       records, in one window from a `START` at `2026-01-01T10:00:00Z` to its `END` at
       `2026-01-01T10:01:00Z`: (a) a `tool_use` stamped exactly at the `START` and one exactly at the
       `END` give `tool_calls == 2`; (b) a Phase-1 prompt, a `stop` and a `tool_result` with
       `is_error` false inside the window give `phases == 1`, `tool_calls == 0` and `errors == 0`;
       (c) a `tool_use` stamped `2026-01-01T12:00:30+02:00` gives `tool_calls == 1`, and one
       stamped `2026-01-01T10:00:30+02:00` gives `tool_calls == 0`; (d) a `MILESTONE_START`
       stamped `2026-01-01T12:00:00+02:00` gives a window whose `start` equals
       `2026-01-01T10:00:00Z` and whose `start.utcoffset()` is 2 hours: the offset is kept, not
       converted to UTC; (e) a `tool_use` whose `tool_use_id` is the `int` `7`, with no result,
       then a `tool_use` in its session at a later time give `tool_calls == 2` and `errors == 0`:
       only a call with a `str` `tool_use_id` can go unanswered; (f) a `tool_use` stamped
       `2026-01-01T10:00:30`, with no offset, gives `tool_calls == 1`: a naive time is UTC.
  (56) **The phases (§4.1.2)** — REQUIRED, by property: `prompt_phase` gives `1`, `2` and `3` for
       prompts holding `This invocation is Phase 1`, `2` and `3`, and `None` for a prompt beginning
       `<task-notification>`, for a typed prompt (`Phase 2 next` included: it names a phase without
       the sentence), and for a record with no `prompt`. REQUIRED, by
       property: a prompt beginning `<task-notification>` that also holds
       `This invocation is Phase 2` gives `None`. REQUIRED, by
       property, in one window: a Phase-1 prompt (session `a`), a notice (`a`), a Phase-1 prompt in
       session `b` (a retry), a Phase-2 prompt (`c`) and a prompt with no `prompt` key give
       `phases == 2`. REQUIRED, by property: a prompt holding `This invocation is Phase 12` gives
       `12`.
  (57) `build_rollup` returns one row per window, in order, with the fixture's
       expected values (the committed `sample_run` fixture yields exactly three rows, whose
       `declarations` are `"3"`, `"0"` and `"-"`: window 3 is open, though it has an entry):

       | index | status     | duration_s | tool_calls | errors | phases | phase1_s | phase2_s | p1_llm_s, p1_test_s | p2_llm_s, p2_test_s | other_s | activity |
       |-------|------------|------------|------------|--------|--------|----------|----------|---------------------|---------------------|---------|----------|
       | 1     | `complete` | 42.5       | 2          | 2      | 1      | 0.0      | `None`   | 0.0, 0.0            | `None`, `None`      | 42.5    | `""`     |
       | 2     | `complete` | 63.0       | 1          | 1      | 1      | 0.0      | `None`   | 0.0, 0.0            | `None`, `None`      | 63.0    | `""`     |
       | 3     | `""` (open)| `None`     | 1          | 0      | 0      | `None`   | `None`   | `None`, `None`      | `None`, `None`      | `None`  | `""`     |

       (Row 1's `Read` and row 2's pytest call have no result and a later record in their session,
       so each counts in `errors`.)
  (58) `resolve_event_sources` raises `FileNotFoundError` when `.claude` is absent
       (point it at a `tmp_path`), and picks the newest lifecycle file when `thread`
       is `None`. REQUIRED, by property: the tuple's first element is the lifecycle stream and its
       second is `.claude/claude_code_events.jsonl`, with and without a `thread`. With no `thread`
       it is the newest lifecycle stream, though the hook log is newer still. In a `.claude/`
       holding two lifecycle streams, with `thread` naming the one that `os.utime` made older, it
       is the named stream. REQUIRED, by property: with no `thread`, a directory `dir.jsonl` that
       `os.utime` made newer than a file `file.jsonl` beside it is the lifecycle stream picked: a
       directory so named is a candidate too.
  (59) `read_jsonl` returns `[]` for a missing path, skips an unparseable line, and raises
       `OSError` when the path is a directory. REQUIRED, by property: a file holding bytes that
       are not UTF-8 does not raise; a line that is not JSON once decoded is skipped, so is a
       line that is JSON but no object (`"text"`, `7`, `[1, 2]`), and a
       record whose string holds such a byte is kept, the byte read as `U+FFFD`. REQUIRED, by
       property: a line of 200 000 `[` (nested too deeply to parse) is skipped without raising,
       and the object lines before and after it are read.
  (60) **File order and the orphan `END` (§4.1.2)** — REQUIRED, by property: an `END` alone
       yields no window; and `START 1`, `START 2`, `END 2`, `END 1` give window 1 ending at
       `START 2`'s timestamp as `"interrupted"` with `duration_s` `None`, window 2 complete with
       its own `END`'s values, and no third window: the late `END 1` is discarded. REQUIRED, by
       property: `START 1` and then `END 2` give one window, `1`, still open (`end is None`,
       `status == ""`, `duration_s` `None`): an `END` for another index closes nothing.
  (61) **An unparseable timestamp (§4.1.2)** — REQUIRED, by property: a `MILESTONE_START` whose
       `timestamp` is `"not-a-time"` yields no window, and so does one with no `milestone_index`;
       a CLI `tool_use` with that timestamp is counted in no rollup row (its feed half is (38)).
  (62) **The three `FileNotFoundError` messages (§4.1.2)** — REQUIRED, by property: each of the
       three conditions raises with its exact message, the `<…>` filled with the path; a `.claude`
       that is a regular file raises the first message, with no `thread` and with one (e.g.
       `thread="t"`), never `Lifecycle file not found`.
  (63) **Read-only:** capture the fixture files' bytes and `st_mtime_ns` before and after
       `load_rollup`; assert they are unchanged. REQUIRED, by property (§5.1): the source of
       `data.py` holds exactly one `open(`, and none of `write_text`, `write_bytes`, `.write(`,
       `mkdir`, `unlink`, `rmdir`, `os.remove`, `rename`, `shutil`, `touch(` or a `"w"` or `"a"`
       mode string.
  (64) REQUIRED, by property: a matched `END` whose `duration_seconds` is `"12.5"`, `true`, `null`
       or a list gives that window `duration_s` `None`, its `status` kept; an `int` `7` gives `7.0`;
       the `int` `10**400` (valid JSON, too large for a `float`) gives `None`, not a raise.
       REQUIRED, by property: a matched `END` whose `status` is absent, `null`, `5`, `true` or a
       list gives that window `status == ""`. REQUIRED, by property: a matched `END` whose
       `duration_seconds` is `1e400` (a JSON float, read as `inf`) raises nothing in
       `load_rollup`: its row has `duration_s == inf` (`list_projects`' half is (20)).
  (77) **The declarations read (§4.1.3)** — REQUIRED, by property, on a `tmp_path` project whose
       `.ai/RETROSPECTIVE.md` holds these entries, in this order: Milestone 12, its section holding
       three declarations; Milestone 5, its section
       (`(REQUIRED)`) holding a `-   **What I did:**` line (three spaces after the `-`), a
       `- **What I did:**` line and an indented `  - **What I did:**` line, then a
       `### Future Improvements` section holding a fourth, unindented; Milestone 4, its
       section heading with no suffix and no declaration in it; Milestone 3, with no such section; Milestone 3 again, older,
       with one declaration; Milestone 2, with one; `## Notes`, with a section holding one; Milestone 1, with no such
       section; then `## Appendix`, with a section holding one: `read_declarations` gives
       `{12: "3", 5: "2", 4: "0", 3: "?", 2: "1", 1: "?"}`: the number is read whole, and any
       line starting `## ` ends an entry. A byte in it that is not
       UTF-8 changes nothing. REQUIRED, by property: with that file missing, and with a directory
       in its place, it gives `{}`, and `load_rollup` on a copy of `sample_run`'s streams gives
       three rows whose `declarations` are `"-"`.
  (78) **The row a count goes to (§4.1.3)** — REQUIRED, by property: `START 1`, `START 1`, `END 1`,
       `START 2`, `END 2`, `START 4`, `END 4` (`status` `failed`) and `START 3`, with
       `declarations` `{1: "2", 2: "0", 3: "1"}`, give rows whose `declarations` are `"-"`, `"2"`,
       `"0"`, `"-"`, `"-"`, with `now` `None`, live and stale alike; with no `declarations`
       argument every row's is `"-"`.
  (79) **What another program imports: the rollup** — REQUIRED, by property: `load_rollup` and
       `MilestoneRollup` are in `delta_tui.__all__`. The signature, its annotations resolved with
       `typing.get_type_hints`, is `load_rollup(project_dir: Path, thread: str | None = None,
       now: datetime | None = None) -> list[MilestoneRollup]`: `project_dir` has no default, and
       `thread`'s and `now`'s are `None`. `MilestoneRollup` has, among its
       fields, `index`, `tool_calls` and `errors` (`int`), `status` and `activity` (`str`), and
       `duration_s`, `p1_llm_s`, `p1_test_s`, `p2_llm_s`, `p2_test_s` and `other_s`
       (`float | None`): a later field may be added. `load_rollup` on
       `sample_run` with `now` 30 s after window 3's `START` gives that row `duration_s == 30.0`,
       and rows 1 and 2 as with no `now`. It raises `FileNotFoundError` on a directory with no
       `.claude/` and on a `thread` that has no stream, and `OSError` on a lifecycle stream that is
       a directory.
- **The phase times (§4.1.2)** — REQUIRED, by property, each in one window (times in seconds
  from its `START`; `a`, `b`, `c` are sessions; `x→y` is a `tool_use` at `x` and its
  `tool_result`, same `tool_use_id`, at `y`):
  (1) Phase 1 in `a` at 10, `stop` 70, a notice in `a` at 80, `stop` 90; Phase 1 in `b` (a
      retry) at 120, `stop` 150; Phase 2 in `c` at 180, `stop` 225 give `phase1_s == 110.0` and
      `phase2_s == 45.0`; without `c`'s records, `phase2_s` is `None`. A `tool_result` in `a` at
      100, after its last `stop`, gives `phase1_s == 120.0`: a span runs to its session's latest
      record of any `type`. Phase 1 in `a` at 0, `stop` 50, and Phase 1 in `b` at 30, `stop` 80,
      give `phase1_s == 80.0`: overlapping sessions count their union, not the sum `100.0`.
  (2) Phase 1 in `a` at 0; Bash `.venv/bin/pytest -q` 10→40; a `Read` 20→25; Bash
      `git status` 50→60; two `Read`s 70→80 and 75→85; `stop` 120; Phase 2 in `c` at 130, Bash
      `python -m pytest tests` 140→170, a `Read` 172→175, `stop` 180, in a window whose `END` at
      185 has `duration_seconds` `185` give `phase1_s == 120.0`, `phase2_s == 50.0`,
      `p1_llm_s == 65.0`, `p1_test_s == 30.0`, `p2_llm_s == 17.0`, `p2_test_s == 30.0` and
      `other_s == 43.0`, the five adding up to `duration_s`. A Phase-3 prompt in `d` at 181 and
      its `stop` at 183 added give `phases == 3` and change none of those values: a phase other
      than 1 and 2 has no time of its own, so its time stays in `other_s`. The same hook-log
      records in reverse file order, the lifecycle stream unchanged (its `START` and `END` stay
      in order, since windows are paired in file order, (60)), give the same values: a window's
      records are read in time order, whatever their order in the file. REQUIRED, by property:
      Phase 1 in `a` at 0, Bash `.venv/bin/pytest -q` 10→30 and a second 15→20, and `stop` 40
      give `p1_test_s == 20.0`, not `25.0`: overlapping test runs count their union. REQUIRED, by
      property: Phase 1 in `a` at 0, Bash `.venv/bin/pytest -q` at 10 with a result at 20 and a
      second result for the same call at 40, and `stop` 50 give `p1_test_s == 10.0` and
      `p1_llm_s == 40.0`: a call ends at its first result. REQUIRED, by property: Phase 1 in `a`
      at 0, the same call at 10, `stop` 20, and the call's result at 45 in a record of session
      `b` give `phase1_s == 20.0`, `p1_test_s == 10.0` and `p1_llm_s == 10.0`: a call is clipped
      to its session's span, so no part is below `0`.
  (3) Phase 1 at 0, a Bash pytest `tool_use` with no `tool_use_id` at 10 and its result at
      40, `stop` 60 give `phase1_s == 60.0` and `p1_llm_s`, `p1_test_s` and `other_s` `None`;
      a `tool_use_id` that is not a `str` (the `int` `7`) gives the same `None`s. REQUIRED, by
      property: Phase 1 in `a` at 0, a `Read` at 10 with no `tool_use_id`, `stop` 20, Phase 2 in
      `b` at 30 and `stop` 40, in a window whose `END` is at 50, give `p1_llm_s` and `p1_test_s`
      `None`, `p2_llm_s == 10.0`, `p2_test_s == 0.0` and `other_s` `None`: only the phase that
      lacks the id loses its split.
  (4) A call with no result: Phase 1 at 0, Bash `uv run pytest` at 30 with no result, a
      `Read` 40→45 give `phase1_s == 45.0`, `p1_test_s == 10.0` (the call ends at the `Read`'s
      `tool_use`), `p1_llm_s == 30.0` and `errors == 1`. Phase 1 in `a` at 0, Bash
      `uv run pytest` at 30 with no result and no later record in `a`, then Phase 2 in `b` at 35,
      give `errors == 0`. Two `Read`s with no result and no `session_id` (the key absent, or
      `null`), at 10 and 20, give `tool_calls == 2` and `errors == 0`. A later record has a later
      timestamp: Phase 1 at 0, Bash `uv run pytest` at 10 with no result and a `stop` also at 10,
      later in the file, give `errors == 0`; and Phase 1 at 0, Bash `uv run pytest` at 10 with no
      result, a `Read` also at 10 (later in the file) answered at 12, and a `stop` at 40 give
      `p1_test_s == 2.0`, `p1_llm_s == 38.0` and `errors == 1` (the call ends at the `Read`'s
      result, not at its `tool_use`).
  (5) A 10 s call in Phase 1 is test time for Bash `.venv/bin/pytest -q tests/test_data.py`
      and Bash `python -m pytest`, and other tool time for Bash `ls .pytest_cache`, Bash
      `ls mypytest`, Bash
      `cat pytest.ini`, Bash `pip install pytest-timeout`, Bash `git diff`, a `Read` whose `tool_input` `command` is `pytest`, and a Bash call whose
      `tool_input` is `null`, the string `ls` (not an object) or `{}` (no `command`): no raise.
  (6) A typed prompt in `a` at 0, Phase 1 in `a` at 15 and a `stop` at 70 give
      `phase1_s == 55.0`: a session's earliest prompt WITH a `prompt_phase` names its phase,
      whatever prompt came before it. Phase 1 in `a` at 0, Phase 2 in `a` at 20 and a `stop` at 50
      give `phase1_s == 50.0` and `phase2_s` `None`: a later phase prompt does not rename the
      session. A Phase-1 prompt with no `session_id` at 0 and a `stop` in
      `a` at 50 give `phases == 1` and `phase1_s` `None`: a phase prompt with no session opens no
      span.
  (85) Two phases that overlap: Phase 1 in `a` at 0, `stop` 60, and Phase 2 in `b` at 40, `stop`
      90, in a window whose `END` at 90 has `duration_seconds` `90`, give `phase1_s == 60.0`,
      `phase2_s == 50.0`, `p1_llm_s == 60.0`, `p2_llm_s == 50.0` and `other_s == -20.0`: the
      five parts still add up to `duration_s`, and the remainder is not clamped to `0`.
- **The open row on the clock (§4.1.2)** — REQUIRED, by property, each on a window opened at
  0 s with no `END` (`now` given as that many seconds after its `START`):
  (7) Phase 1 at 0 and Bash `uv run pytest` at 30 with no result: `now` 50 gives
      `p1_test_s == 20.0` and `now` 60 gives `30.0`, with `duration_s` `50.0` / `60.0`,
      `p1_llm_s == 30.0`, `other_s == 0.0` and `activity == "P1 Test"`; `now=None` gives
      `phase1_s == 30.0`, `p1_test_s == 0.0`, `duration_s` and `other_s` `None`, and
      `activity == ""`. REQUIRED, by property: the same call followed by a `Read` 40→45 in `a`, at
      `now` 60, gives `p1_test_s == 10.0`, `p1_llm_s == 45.0`, `other_s == 5.0`,
      `activity == "P1 LLM"` and `errors == 1`: a call with no result but a later record ends at
      that record, in the session that runs to `now` as in any other.
  (8) The same records with `now` 631 (past the cap: `STALE_AFTER_S = 600.0` after the call at
      30) give the `now=None` row with `activity == "(stale)"`; `now` 629 gives `"P1 Test"`, and
      so does `now` 630, exactly at the cap (stale is MORE than the cap). A window with no record
      at all is measured from its `START`: `now` 601 gives `"(stale)"` and `now` 600 gives
      `"Other"`.
  (9) `activity` is `"Other"` with no record, `"P1 LLM"` after a Phase-1 prompt and after a
      `Read`'s result, `"P1 Test"` for (7), `"Other"` for an unanswered `Read` and after a `stop`,
      `"P2 LLM"` after a Phase-2 prompt that follows a Phase-1 `stop`, `"P2 Test"` for an
      unanswered Bash `.venv/bin/pytest -q` in Phase 2, and `"Other"` after a typed prompt and
      after a Phase-3 prompt. With Phase 1 in `a` at 0, its `stop` at 30 and Phase 2's prompt in
      `b` at 30, `now` 40 gives `"P2 LLM"` and `p2_llm_s == 10.0` when the prompt is later in
      the file, and `"Other"` and `p2_llm_s == 0.0` when the `stop` is: among equal timestamps the
      latest record is the last in the file, for the session that runs to `now` as for
      `activity`. In both orders `p1_llm_s == 30.0`: only the session holding the latest record
      grows.
  (10) Phase 1 at 0 and its `stop` at 20: `now` 30 gives `other_s == 10.0` and `now` 45
      gives `25.0`, `p1_llm_s` staying `20.0`. And a complete window before an open one is the
      same row with `now` as without it.
  (11) (7)'s records with the Bash call at 34.234786 s and `now` at 50.061567 s give
      `other_s == 0.0` exactly, and no time below `0`: the parts are summed as `timedelta`s and
      converted once, never a chain of float subtractions. With the Bash call at 34.234788 s,
      `other_s == 0.0` exactly too: there, `duration_s` minus the sum of the four converted floats
      is below `0` and renders `-0s`.
  (12) (7)'s records with `now` at 25, earlier than the call's record, give `duration_s == 30.0`,
      `p1_llm_s == 30.0`, `p1_test_s == 0.0` and `other_s == 0.0`: `now` is taken no earlier
      than the window's latest record. REQUIRED, by property: a window with no record and `now`
      5 s before its `START` gives `duration_s == 0.0`, `other_s == 0.0` and
      `activity == "Other"`: nor is `now` taken earlier than the `START`.
- **App** (headless, via Textual's `async with app.run_test() as pilot`):
  (65) After mount, the `#rollup` `DataTable` has `row_count` equal to the fixture's
       window count. REQUIRED, by property: the screen holds a `Header`, that table and a
       `Footer`, in that order.
  (66) Pressing `r` (`await pilot.press("r")`) re-reads and leaves the table
       populated (idempotent read — same row count). REQUIRED, by property: on a stream holding
       one `START`, a matching `END` appended after mount shows in that row after `r`. REQUIRED,
       by property: a complete milestone's `Decl` is `-` with no retrospective, `?` after `r` once
       an entry with no `### Assumptions & Spec Gaps` section is written, and `1` after `r` once
       that entry holds the section with one declaration.
  (67) Pressing `q` quits: the binding action is `app.quit` (NOT a bare `quit`, which
       resolves against the screen namespace and no-ops — `action_quit` lives on the
       `App`). Assert on the rollup that `q` reaches `App.action_quit` (e.g. spy it and
       `await pilot.press("q")`); the browser's and the feed's are (21) and (39).
  (68) Pointing the app at a `tmp_path` with no `.claude` yields the single
       explanatory row instead of a crash. REQUIRED, by property: on a project path holding a
       closing markup tag (`<tmp_path>/a[/x]b`), the row renders, its `Status` showing the path as
       written. REQUIRED, by property: when the stream then appears and
       `r` is pressed, the rows are its windows and the explanatory row is gone.
  (69) REQUIRED, by property: on the interrupted records (`START 1`, a `tool_use`, `START 2`, a
       `tool_use` inside window 2, `END 2`, no `END 1`), the interrupted window's `#rollup` row shows
       `Status` `interrupted` and `Duration` `-`.
  (70) REQUIRED, by property: a complete window whose `END` has `duration_seconds` `"12.5"` renders
       `Duration` `-`, not a crash, and so does one whose `duration_seconds` is `10**400`; `r` then
       re-reads it the same way. REQUIRED, by property: an `END` whose `status` is `a[/x]b` renders
       `Status` `a[/x]b`, as written, and one whose `status` is `5` renders its row, not a crash. REQUIRED, by property: `DeltaTuiApp.TITLE == "Delta TUI"`.
  (71) REQUIRED, by property: the columns are `M#`, `Status`, `Duration`, `Tools`, `Errors`,
       `Decl`, `P1 LLM`, `P1 Test`, `P2 LLM`, `P2 Test`, `Other`, and the fixture's first row
       renders `1`, `complete`, `42.5s`, `2`, `2`, `3`, `0s`, `0s`, `-`, `-`, `42s`; its three rows'
       `Decl` cells are `3`, `0`, `-`.
  (72) REQUIRED, by property: an open window with Phase 1 at 0 s, a Bash pytest call from 10 s to
       40.6 s and a `stop` at 100 s, read without a clock, renders `P1 LLM` … `Other` as `69s`,
       `31s`, `-`, `-`, `-`, and its `Status` as `(open)` (no `status` and no `activity`).
       REQUIRED, by property: a complete milestone of 90 s whose Phase 1 (one session) runs from 0
       to 60 s and whose Phase 2 (another) runs from 40 to 90 s renders `Other` as `-20s`.
  (73) REQUIRED, by property: `_load` passes `load_rollup` a `now` that is the current aware time
       (between a time taken before mount and one taken after, on mount and on `r`). The load on
       mount is the first a spy sees and the load on `r` the last: the property is read from
       those two, never from a count of loads, which a poll (§4.7) can raise. With
       `load_rollup` given `now` 50.4 s after the `START` of an open window holding a Phase-1
       prompt at 0 s and an unanswered Bash pytest call at 30 s, the row renders `1`, `P1 Test`,
       `50.4s`, `1`, `0`, `-`, `30s`, `20s`, `-`, `-`, `0s`.
  (82) **The command line (§4.2.2)** — REQUIRED, by property: with `sys.argv` set to
       `["deltatui", "--thread", "q"]`, `parse_arguments()` and `parse_arguments(None)` give
       `thread == "q"`, and `parse_arguments([])` gives `thread` `None`: no `argv` reads the
       command line, and an empty one does not.
  (83) **The rollup keeps its place (§4.2.1)** — REQUIRED, by property, on a stream of 49 complete
       milestones, in a pilot screen 60 columns by 24 rows, where the table overflows on both
       axes (read a position once `scroll_y == scroll_target_y`, and `scroll_x` likewise: keys
       scroll by animation): after `pagedown` and three `right`, `scroll_y > 0` and
       `scroll_x > 0`, and `r` leaves both unchanged; a 50th milestone appended and `r` leave
       both unchanged, with 50 rows. The stream cut to 30 milestones and `r` leave `scroll_y` at
       the new `max_scroll_y`. A `_load` during an animated scroll to row 20
       (`table.scroll_to(y=20, duration=5, immediate=True)`) leaves the view at row 20.
- **Project discovery (§4.3)** — against the committed multi-project fixture
  `tests/fixtures/sample_root/` (two project subdirs, each with a `.claude/`), or a `tmp_path`
  copy of it:
  (13) `list_projects(sample_root)` returns exactly those two (a sibling subdir WITHOUT a
       `.claude/` is skipped), each with `milestones`/`latest_status` filled from its rollup
       (`alpha` → 2 / `complete`, `beta` → 1 / `""` open), and leaves the fixtures unchanged
       (read-only). REQUIRED, by property: in a `tmp_path` copy of `sample_root` that also holds
       a plain file, and a subdirectory whose `.claude` is a regular file, `list_projects`
       returns `alpha` and `beta` only; and `ProjectInfo`'s fields
       are `name`, `path`, `milestones`, `latest_status`, `modified`, in that order.
  (14) Because git does not preserve mtime, the newest-first ORDER is asserted
       deterministically: copy the fixture into `tmp_path` and `os.utime` the two projects'
       `.claude/*.jsonl` to known, distinct times, then assert the newer project sorts first.
  (15) REQUIRED, by property: in a root holding a copy of `sample_root` plus a subdirectory
       whose own permissions forbid a `stat` inside it (`chmod 000`, holding a `.claude/`),
       `list_projects` returns exactly `alpha` and `beta` (that subdirectory is skipped, not
       listed) and does not raise.
  (16) REQUIRED, by property: projects created in the order `zeta`, `beta`, `alpha`, `gamma`,
       whose streams share one mtime, list as `alpha`, `beta`, `gamma`, `zeta`.
  (17) REQUIRED, by property: a project whose `.claude/` holds three `*.jsonl` files has
       `modified` equal to the newest one's mtime, with each of the three in turn made newest
       by `os.utime`. REQUIRED, by property: a `settings.json` in a project's `.claude/`, made
       newer than its stream by `os.utime`, leaves `modified` at the stream's mtime.
  (18) REQUIRED, by property: a project whose `.claude/` holds no `*.jsonl` has
       `modified == 0.0` and `milestones == 0`, and sorts after a project that has a stream.
  (19) REQUIRED, by property: in a root holding a copy of `sample_root` plus a project whose
       lifecycle stream cannot be read (e.g. its `.claude/` holds a directory named
       `gamma-thread.jsonl`), `list_projects` returns all three projects, that one with
       `milestones == 0` and `latest_status == ""`; the browser shows it as `0` / `(none)`
       beside `alpha` and `beta`; and its rollup shows one explanatory row, not a crash (its
       feed's row is (47)).
  (20) REQUIRED, by property: `latest_status` is the last window's: a project whose stream
       holds `START 1` then `START 2` (window 1 interrupted, window 2 open) has
       `latest_status == ""`, and `"complete"` once an `END 2` is appended. REQUIRED, by
       property: a project whose one window's `END` has `status` `complete` and
       `duration_seconds` `1e400` (read as `inf`) lists with `milestones == 1` and
       `latest_status == "complete"`, and `list_projects` raises nothing.
  (80) **What another program imports: the browser** — REQUIRED, by property: `list_projects` and
       `ProjectInfo` are in `delta_tui.__all__`. The signature, its annotations resolved with
       `typing.get_type_hints`, is `list_projects(root: Path) -> list[ProjectInfo]`: `root` has
       no default, so a call without it raises `TypeError`. `ProjectInfo` has `name` (`str`), `milestones` (`int`) and `latest_status` (`str`).
       `list_projects` raises `OSError` on a root that does not exist and on one that is a plain
       file.
- **Selection screen (§4.4)** — headless pilot, mounting `build_app(["--root",
  "<sample_root>", "--refresh-interval", "0"])` unless an item says otherwise:
  (21) The browser shows one `#projects` row per project, and `q` on it reaches
       `App.action_quit` (spy it and `await pilot.press("q")`), never a bare `quit`. REQUIRED, by
       property: the screen holds a `Header`, that table and a `Footer`, in that order.
  (22) An empty `tmp_path` root shows the single row whose first cell equals
       `f"(no projects under {tmp_path})"`, and a `--root` that does not exist shows the single
       row whose first cell equals `f"(cannot list {root})"`, each compared as its `str()`.
       REQUIRED, by property: both rows render, with the path as written, when the root's path
       holds a closing markup tag (`<tmp_path>/e[/x]e`).
  (23) Selecting a row pushes a `RollupScreen` (assert `isinstance(app.screen, RollupScreen)`
       after `pilot.press("enter")`).
  (24) REQUIRED, by property: on an empty root, `enter` on the `(no projects…)` row leaves a
       `SelectionScreen` as the active screen.
  (25) REQUIRED, by property: `enter` on a project that is not on the first row and then
       `escape` makes the same `SelectionScreen` active again, with its cursor on that
       project; in project mode (`--project`), `escape` leaves the `RollupScreen` active, and
       its `check_action("back", ())` is `False`. REQUIRED, by property: on a copy of
       `sample_root` plus `gamma` (a copy of `alpha`), its streams dated by `os.utime` so the rows
       are `alpha`, `beta`, `gamma`, with the cursor on `beta`: `beta` dated newest, `r` gives
       rows `beta`, `alpha`, `gamma` and the cursor on row 0; dated oldest, `alpha`, `gamma`,
       `beta` and the cursor on row 2; with `beta`'s directory removed, `alpha`, `gamma` and the
       cursor on row 1, its old row clamped. The cursor follows its project, not its row.
  (26) REQUIRED, by property: the status cell reads `(open)` for `sample_root`'s `beta` (one
       window, still open), `(none)` for a project whose `.claude/` holds no stream, and
       `complete` for `alpha`. REQUIRED, by property: beside `alpha` and `beta`, a project named
       `p[b]q` whose one window's `END` has `status` `a[/x]b` and `duration_seconds` `10**400`
       shows `p[b]q` and `a[/x]b` as written, and `r` re-reads all three rows. The `Project` and
       `Status` cells are each a `rich.text.Text`: assert the type, since a plain `str` holds the
       same characters and loses its markup only when it is drawn. REQUIRED, by
       property: a project whose one window's `END` has `status` `5` shows its row, not a crash.
  (27) REQUIRED, by property: `SelectionScreen(root)`, `RollupScreen(project_dir)` and
       `DeltaTuiApp()`, built without `refresh_interval`, each hold `refresh_interval == 1.0`; and `DeltaTuiApp()` holds `project_dir is None`.
  (28) REQUIRED, by property: `DeltaTuiApp(root=Path("."), ansi_color=True)` holds
       `ansi_color` true (`**kwargs` reach `App.__init__`). REQUIRED, by property:
       `build_app(["--project", "rel"])` holds `project_dir == Path("rel")`, and
       `["--project", "some/../p"]` holds `Path("some/../p")`: the path as given, neither resolved
       nor normalised. REQUIRED, by property: `build_app(["--root", "/r"])` holds
       `root == Path("/r")`, a `Path`, not the string.
  (29) REQUIRED, by property: `--help` prints a usage line beginning `usage: deltatui `, and
       each of the four flags with its help text (§4.2.2, §4.4).
  (84) **The browser keeps its place (§4.4)** — REQUIRED, by property, on a root of 45 projects,
       `p00` to `p44`, dated by `os.utime` so that they list in that order, in a pilot screen 80
       columns by 24 rows (21 rows in view; read a position once `scroll_y == scroll_target_y`):
       after `down` 30 times and `up` 8 times the cursor is on `p22`, and `r` leaves it there and
       `scroll_y`, above 0, unchanged. With `p22` then dated oldest, `r` puts the cursor on row 44
       with `scroll_y == max_scroll_y`: a cursor that was in view stays in view. With `p22` dated
       back to its place and the view then scrolled to the top (`table.scroll_to(y=0,
       animate=False)`, as the mouse does, which moves no cursor), `r` leaves `scroll_y == 0` and
       the cursor on `p22`, on row 22, out of view; and with `p22` dated oldest again, `r` leaves
       `scroll_y == 0` still: a view scrolled away from the cursor is never pulled back to it.
- **Feed data (§4.5)** — `build_feed` and `load_feed`, on `sample_run` where an item says so
  and otherwise on synthetic records (`sample_run` has no successful `tool_result` and one
  prompt per window):
  (30) `build_feed` on `sample_run` returns events in `ts` order, and its error `tool_result`
       contributes exactly one `tool` event, with `is_error=True`. `load_feed` leaves the
       fixture unchanged (read-only). REQUIRED, by property: in a `.claude/` holding two lifecycle
       streams, `t1.jsonl` (`START 1`) and `t2.jsonl` (`START 2`, `END 2`), each made newest in turn
       by `os.utime`, `load_feed(project, "t1")` gives milestone events for `M1` only and
       `load_feed(project, "t2")` for `M2` only.
  (31) A successful `tool_result` contributes NO `tool` event. REQUIRED, by property: a Bash
       `tool_use` whose `writes` is `["/b/tests/test_x.py", "/b/conftest.py"]`, answered by a
       successful result 1 s later, both in window 1, gives `tool` (`Bash`) and then a `write` at
       the result's `ts`, its `milestone` `1`, labelled `test_x.py, conftest.py`; answered by an error result, `tool`, `tool`
       (`is_error`), `write`; with no result, only the `tool`; with `writes` `[]`, absent or not
       a list, no `write`. Answered by two successful results, 1 s and 2 s after it, it gives one
       `write`, at the first. With `writes` `[7, "/b/x.py"]`, the `write` is labelled `x.py`; with
       `[7]`, there is no `write`. With `[""]`, `["/"]` or `["", "/"]` there is no `write`, and with
       `["", "/b/x.py"]` the `write` is labelled `x.py`. Answered only by a successful result whose
       `tool_use_id` is another call's, it gives only the `tool`: no `write`.
  (32) REQUIRED, by property, on one window's records in this order: a Phase-1 prompt
       (session `a`), a `tool_use` (`a`), a `stop` (`a`), a notice (`a`), a `tool_use` (`a`), a
       `stop` (`a`), a Phase-2 prompt (`b`) and a `stop` (`b`): the feed's non-milestone events
       are `prompt` (phase 1), `tool`, `stop`, `tool`, `prompt` (phase 2), `stop`.
  (33) REQUIRED, by property: a `user_prompt_submit` with no `prompt`, and one with a typed
       prompt, emit nothing, and a `stop` with no `session_id` after them emits `stop`.
  (34) REQUIRED, by property: a Phase-1 prompt (session `a`), a notice (`a`) and a `stop`
       (`a`) give `prompt`, `stop`; a `stop` (`x`), a typed prompt (`x`) and a `stop` (`x`) add
       nothing. REQUIRED, by property: a `stop` (`a`) at 1, a Phase-1 prompt (`a`) at 2 and a `stop`
       (`a`) at 3 give `prompt` at 2 and `stop` at 3: a `stop` before its session's phase prompt
       emits nothing. REQUIRED, by property: a Phase-1 prompt (`a`) at 1, a `stop` (`a`) at 2, a
       Phase-2 prompt (`a`) at 3 and a `stop` (`a`) at 4 give `prompt`, `stop`, `prompt`, `stop`:
       each phase prompt gets its own `stop`. REQUIRED, by property: a `stop` (`a`) at 2 written
       in the file before a Phase-1 prompt (`a`) at 1 gives `prompt`, `stop`: records are paired
       in `ts` order, not file order. REQUIRED, by property: `tool_use`s named `Second` at 5
       (`tool_use_id` `b`), `First` at 5 (`a`) and `Early` at 1 (`c`), in that file order, give
       tools labelled `Early`, `Second`, `First`: `ts` order, and file order among equal `ts`.
  (35) In one window, a Phase-1 prompt (session `a`), a notice (`a`), a Phase-1 prompt in
       session `b` (a retry), a Phase-2 prompt (`c`) and a prompt with no `prompt` key: the
       feed's `phase` values are `[1, 1, 2]`.
  (36) REQUIRED, by property, on the interrupted records (`START 1`, a `tool_use`, `START 2`, a
       `tool_use` inside window 2, `END 2`, no `END 1`): the second tool event is attributed
       to `M2`; the `milestone_start` event of `START 2` has `milestone == 2`; and a
       `tool_use` stamped exactly at `START 2`'s instant (added for this test only) is
       attributed to `M1`, the first window in start order that contains it. `attribute_milestone`
       given those windows in reverse order still returns `1` for that instant: it scans in
       start order, whatever the list's order. REQUIRED, by property: a `tool_use` stamped
       exactly at `START 1`'s instant is attributed to `M1`: a window holds its `start`.
  (37) REQUIRED, by property, in one window: a `tool_use` marked `foreman_session: true`;
       then, in its session and marked `false`, a second `tool_use` and the error
       `tool_result` that answers it; a Phase-1 prompt in session `x` marked `false`; and a
       `stop` with no `session_id` marked `false` (a `stop` in a session would emit nothing either way): the feed's only
       non-milestone event is the `true` record's `tool`; with the key removed from every
       record, all five records give their events. REQUIRED, by property: a `tool_use` whose
       `foreman_session` is `null`, `0` or the string `"false"` gives its `tool`.
  (38) REQUIRED, by property: a CLI `tool_use` whose `timestamp` is `"not-a-time"` gives no
       feed event. REQUIRED, by property: a `MILESTONE_START` with no `milestone_index`, one with
       no `timestamp`, one whose `timestamp` is `"not-a-time"` and a `MILESTONE_END` with no
       `milestone_index` give no feed event (§4.5: a record §4.1.2 skips is skipped here too).
  (81) **What another program imports: the feed** — REQUIRED, by property: `load_feed` and
       `FollowEvent` are in `delta_tui.__all__`. The signature, its annotations resolved with
       `typing.get_type_hints`, is `load_feed(project_dir: Path, thread: str | None = None) ->
       list[FollowEvent]`: `project_dir` has no default, so a call without it raises `TypeError`,
       and `thread`'s is `None`. `FollowEvent` has `kind` (`str`), `ts` (`datetime`), `milestone`
       (`int | None`), `label` (`str`), `phase` (`int | None`) and `is_error` (`bool`). On a
       `tmp_path` project whose streams hold `START 1`, a Phase-1 prompt, a `Bash` call whose
       `writes` names a file, a `tool_use` marked `foreman_session: false`, the call's successful
       result, a `stop` stamped with no offset and `END 1`, `load_feed` gives the kinds
       `milestone_start`, `prompt`, `tool`, `write`, `stop`, `milestone_end`, in that order, each
       `ts` timezone-aware, and nothing from the marked record. It raises `FileNotFoundError` on a
       directory with no `.claude/` and on a `thread` that has no stream, and `OSError` on a
       lifecycle stream that is a directory.
- **The framework's field names (§9)** — REQUIRED, each specified by the PROPERTY it asserts and
  NOT by a test name (names are the builder's):
  (74) a `tool_use` event's feed label is its `tool_name`; a record that names its tool
       only as `toolName` gets the empty label `""`. A `tool_use` whose `tool_name` is `null` or
       `7`, and an error `tool_result` whose `tool_name` is `null` or `7`, get the label `""`.
  (75) an error `tool_result`'s feed event carries that record's `tool_name` as its label
       (on `sample_run`: exactly one error event, labelled `Edit`); an `is_error: true` record
       that names its tool only as `toolName` gives an error event labelled `""`; a `tool_result`
       with only `isError: true` gives no `tool` event.
  (76) `build_rollup` counts a `tool_result` as an error by `is_error` alone: a record
       with only `isError: true` is not counted.
- **Feed screen (§4.6)** — headless pilot; each REQUIRED item is specified by the PROPERTY it
  asserts and NOT by a test name:
  (39) Mounting the feed shows one `#feed` row per event, between a `Header` and a `Footer`; pressing `r` with no new events
       appends nothing (row_count unchanged — incremental, no duplication); `f` from a
       `RollupScreen` pushes a `FeedScreen`; `q` on the feed reaches `App.action_quit`.
       REQUIRED, by property: `RollupScreen.BINDINGS`' keys are `r`, `q`, `f`, `escape`, in that
       order, and `FeedScreen.BINDINGS`' are `r`, `q`, `escape`, in that order. REQUIRED, by
       property: `FeedScreen(project_dir)`, built without `refresh_interval`, holds
       `refresh_interval == 1.0`. REQUIRED, by
       property: with two lifecycle streams, `one.jsonl` (`START 1`) and `two.jsonl` (`START 7`,
       made newest by `os.utime`), `--thread one` opens a rollup whose only row's `M#` is `1`, and
       `f` then opens a feed whose first row's `M#` is `M1`.
  (40) REQUIRED, by property: prompts naming Phases 1, 2 and 3 render `↓ Phase 1 · Implement`,
       `↓ Phase 2 · Retrospective` and `↓ Phase 3`. REQUIRED, by property: a `write` event
       labelled `test_x.py, conftest.py` renders `✎ test_x.py, conftest.py`. REQUIRED, by
       property: a `stop` renders `stop`, and a `tool_use` after the last window's `END` renders
       `M#` `-`. REQUIRED, by property, each shown as written: an `END` whose `status` is `a[/x]b`
       renders `◼ END (a[/x]b)`, a `tool_use` whose `tool_name` is `a[/x]b` renders `· a[/x]b`, and
       a Bash call whose `writes` is `["/b/app/[id].tsx"]`, answered, renders `✎ [id].tsx`.
       REQUIRED, by property: an `END` whose `status` is `5` renders `◼ END ()`. REQUIRED, by
       property: with the time zone fixed to `Asia/Kolkata` (`TZ` set, then `time.tzset()`; both
       undone after the test), a `tool_use` stamped `2026-01-01T12:00:05+02:00` renders `Time`
       `15:30:05` and one stamped `2026-01-01T10:00:40Z` renders `15:30:40`: local time. Any test
       that reads `Time` fixes the zone so, and never relies on the host's.
  (41) REQUIRED, by property: a stream that shrinks removes no row: after the hook log is
       emptied and `r` is pressed, the row count is unchanged. When the hook log is then
       restored and `r` is pressed, the rows are unchanged again (no row appended twice); one
       event appended after that, and `r`, adds one row.
  (42) REQUIRED, by property (§8): `delta_tui.__all__` names no screen class (`RollupScreen`,
       `SelectionScreen`, `FeedScreen`). REQUIRED, by property (§4.5): `FollowEvent`'s fields
       are `kind`, `ts`, `milestone`, `label`, `phase`, `is_error`, in that order, and assigning
       one on an instance does not raise (a plain dataclass, not frozen). `FollowEvent("stop", ts,
       None)` holds `label == ""`, `phase is None` and `is_error is False`.
  (43) REQUIRED, by property (§4.6), on a feed with more rows than fit in the pilot's screen
       (read the scroll position after `await pilot.pause()` and once
       `scroll_y == scroll_target_y`: `scroll_end` lands after a refresh, and a key scrolls by
       animation, so on a loaded host one pause can read a position on the way): after mount, `scroll_y == max_scroll_y > 0`; after events are appended and `r`
       is pressed, it is at the new `max_scroll_y`; after `up`, an append and `r` leave
       `scroll_y` unchanged; after `ctrl+end`, an append and `r` bring it to the new
       `max_scroll_y`. REQUIRED, by property: at the bottom, a failed load (the `.claude/` moved
       away) and `r` leave `scroll_y == max_scroll_y`, the error row in view.
  (44) The error row (§4.6), REQUIRED, by property: a feed on a `tmp_path` with no `.claude`
       shows one row after mount and still one after two more `r` presses. REQUIRED, by
       property: on a project path holding a closing markup tag (`<tmp_path>/a[/x]b`), the row
       renders, its message showing the path as written.
  (45) The error row, REQUIRED, by property: when the stream then appears (copy
       `sample_run/.claude` in) and `r` is pressed, the rows are that one error row plus one
       per event.
  (46) The error row, REQUIRED, by property: fail, succeed, then fail twice: the rows are
       1 + the events + 1.
  (47) REQUIRED, by property: the feed of a project whose lifecycle stream cannot be read (e.g.
       its `.claude/` holds only a directory named `gamma-thread.jsonl`) shows one explanatory
       row, not a crash.
- **Auto-refresh (§4.7)** — headless pilot:
  (48) With `--refresh-interval 0` no interval is scheduled on any screen, the browser included
       (browser mode through `enter` and `f`, and project mode), and manual `r` still works.
  (49) With a positive interval each screen (browser, rollup, feed) wires exactly one
       `set_interval` to `_load` (assert e.g. via a spy/monkeypatched `_load` invoked after
       advancing the Textual clock, or that a timer is registered). REQUIRED, by property, at an
       interval of `0.05` s: in browser mode, while the pushed `RollupScreen` is active the browser
       re-reads nothing for `0.3` s, and after `escape` it re-reads again; in project mode, while
       the pushed `FeedScreen` is active the rollup re-reads nothing, and after `escape` it
       re-reads again.
  (50) Read-only holds under interval refresh. REQUIRED, by property: a rollup, a feed and a
       browser, each mounted at a positive interval over a `tmp_path` copy of its fixture
       (`sample_run`, `sample_root`), leave every file's bytes and `st_mtime_ns` unchanged
       after the interval fires and `r` is pressed.
  (51) REQUIRED, by property: the source of `app.py` and `data.py` names none of `watchdog`,
       `inotify` and `threading` (§5.4; §4.7: no thread).
  (52) **Cursor affordance (§4.7):** `SelectionScreen`'s `#projects` table is
       `cursor_type="row"` (actionable) and preserves the cursor across a `_load` tick —
       move it off row 0, call `_load`, it stays put (not snapped to 0); a stale index past
       the new end clamps into range without crashing. `RollupScreen`'s `#rollup` table is
       `cursor_type="none"` (inert summary — no misleading select-cursor), and so is
       `FeedScreen`'s `#feed` table (inert read-out).
### 7.2 Verification Gate (mapped to no milestone)

Run by the Project Architect on a finished build whose suite is green; the coding agent does not
run it. Each step states what it checks, and the gate script is the architect's. A failure is
fixed by amending this contract, never by editing the built code.

1. **Rebuild differential.** Diff the build's `delta_tui/` and `tests/` against this
   repository's. A behaviour this contract prescribes that the build lacks is a finding. A
   difference inside a silence is recorded, not failed.
2. **Real framework builds.** Over every build under the framework's `data/` that has a lifecycle
   stream (§9): `load_rollup` returns one row per `MILESTONE_START` record that has a
   `timestamp` and a `milestone_index`; every feed `tool` event whose record carries a
   `tool_name` has that name as its label; no feed event and no rollup count comes from a hook
   record whose `foreman_session` is `false`; no feed event comes from a `user_prompt_submit`
   whose `prompt_phase` is `None`, and the feed holds no more `stop` events than `prompt` events;
   every rollup row's times (read with `now` the current time) are `None` or `>= 0`, save that
   `other_s` may be negative on a row where a Phase-1 and a Phase-2 session's spans overlap, by no
   more than the length of that overlap (§4.1.2); and where `other_s` is set the five rendered parts that are set add up to
   `duration_s`;
   `build_app(["--root", <data>, "--refresh-interval", "0"])` mounts one `#projects` row per subdirectory with a `.claude/` (§4.3), a build with no
   lifecycle stream showing `0` / `(none)`; each row's `declarations` is `-`, or agrees with the
   console's `harvest_retrospective` for that build and milestone (`?` where the entry has no
   spec-gaps section); and the bytes and mtime of every stream file and every
   `.ai/RETROSPECTIVE.md` are unchanged afterwards.
3. **A growing stream.** Copy one real build to a temporary directory and mount its feed. Append
   events to its streams, one of them a hook record marked `foreman_session: false`: one `r`
   appends exactly the other new events, and the feed's view is at its bottom after mount and
   after the `r`. Then append a lone
   `MILESTONE_START` to the copy's lifecycle stream: a browser over the temporary directory shows
   that build's status as `(open)`. On the rollup of a real build with more milestones than fit
   the screen, scrolled down, a `_load` leaves the view where it was, and so it does on the browser over the
   real root, scrolled away from its cursor. On the browser over the real root, move the cursor off row 0:
   a `_load` leaves it on the same project, and `enter` then `escape` makes the same browser
   active again, with its cursor on that project.
4. **Packaging.** In a fresh virtual environment, `pip install -e .` succeeds, and
   `deltatui --help` exits 0 and prints each of the four flags with its help text.
5. **Test names.** In every module under the build's `tests/`, an `ast` walk finds no name
   defined twice by a `def` or an `async def`, at module level or within one class: Python keeps
   only the second, so the first is never collected, and nothing else reports it.
6. **Human Verification Gate (Post-QA).**
   - **Trigger:** steps 1–5 pass.
   - **Action:** in a real terminal, run the build's own `deltatui`
     (`<build>/.venv/bin/deltatui --root <framework>/data`) while another framework build runs.
     That build is a fresh to-do subject build (the `TodoCli` directive, built unchanged and never
     promoted), started for the step with `deltactl init todo-<NN>-<N> --source <todo-cli checkout>
     --template todo`, `deltactl plan` and `deltactl run`, at a point where the framework writes
     `foreman_session` (§9), so that its hook log carries the key. The gate report's step-6 row
     names the build watched.
   - **Success:** the browser lists the running build first, with status `(open)`; `enter`
     opens its rollup, which shows each milestone's `P1 LLM`, `P1 Test`, `P2 LLM`, `P2 Test`
     and `Other` in whole seconds; the open milestone's `Duration` and one of those cells grow
     every second, also during a long model turn or a long pytest run, and its `Status` names
     that cell; `f` opens its feed; the feed opens on its newest row, shows each milestone's
     `↓ Phase 1 · Implement` and `↓ Phase 2 · Retrospective` with one `stop` after each and no row
     for a background-task notice, grows at the bottom as the build runs and keeps the newest row
     in view, and holds still once scrolled up; the newest row's `Time` agrees with the
     terminal's own clock; `escape` goes back
     from the feed to the rollup and from the rollup to the browser; the browser's cursor stays
     on its project across refreshes, as running builds change places; `q` quits from every screen; a Claude Code session the Foreman did not
     start, run with its shell inside the subject build, makes a tool call that adds no row to
     the feed.
   - **Integration harness:** steps 2 and 3 are its automated half.

## 8. Structure

```
delta_tui/__init__.py         # exports the data models + readers (below)
delta_tui/data.py             # §4.1 rollup + §4.3 discovery + §4.5 feed (read-only)
delta_tui/app.py              # §4.2 Rollup / §4.4 Selection / §4.6 Feed screens
                              #   + §4.7 auto-refresh + DeltaTuiApp / entry
tests/test_data.py            # §4.1/§4.3/§4.5 coverage (fixture-backed, read-only assert)
tests/test_app.py             # §4.2/§4.4/§4.6/§4.7 coverage (headless run_test pilot)
pyproject.toml                # dep: textual; dev: pytest, pytest-asyncio, pytest-timeout
pytest.ini                    # pythonpath = . ; testpaths = tests ; asyncio_mode = auto ; --timeout=10
```

`delta_tui.__all__` names exactly the data layer's models and readers, and no screen class:
`MilestoneWindow`, `MilestoneRollup`, `read_jsonl`, `resolve_event_sources`,
`milestone_windows`, `prompt_phase`, `read_declarations`, `build_rollup`, `load_rollup` (§4.1);
`ProjectInfo`,
`list_projects` (§4.3); `FollowEvent`, `attribute_milestone`, `build_feed`, `load_feed`
(§4.5).

**The names another program imports.** `deltaweb`, a web viewer of the same builds, imports these
six from `delta_tui`: `load_rollup` and `MilestoneRollup` (§7.1 (79)), `list_projects` and
`ProjectInfo` ((80)), `load_feed` and `FollowEvent` ((81)). Each keeps the parameters, defaults,
annotations and fields its case gives, in every release; a new field goes last, with a default. A
change to one is a change in both repositories, made through a request (`REQUEST_tui_<topic>.md`
in deltaweb's `.ai/reports/`) and named in the release record.

The fixtures come with the template (§3), in the framework's format (§9):

```
tests/fixtures/sample_run/.claude/sample-thread.jsonl          # one build: lifecycle (3 windows, the third open)
tests/fixtures/sample_run/.claude/claude_code_events.jsonl     # one build: hook log
tests/fixtures/sample_run/.ai/RETROSPECTIVE.md                 # one build: entries for milestones 3, 2, 1
tests/fixtures/sample_root/alpha/.claude/alpha-thread.jsonl    # a root: alpha, 2 complete windows
tests/fixtures/sample_root/alpha/.claude/claude_code_events.jsonl
tests/fixtures/sample_root/beta/.claude/beta-thread.jsonl      # beta, 1 open window
tests/fixtures/sample_root/beta/.claude/claude_code_events.jsonl
tests/fixtures/sample_root/notaproject/notes.txt               # a subdirectory with no .claude/
```

## 9. The Framework Interface (what this target reads)

deltatui reads a Directive Loop build's output and nothing else. It imports no framework code. It
reads only the items below, and a change to any of them is a change in both repositories, made
through a request (`REQUEST_tui_<topic>.md` in the framework's `.ai/reports/`).

| item | form | producer |
|---|---|---|
| a build root | a directory whose immediate subdirectories are builds (`<framework>/data/`) | the framework's `init` |
| the lifecycle stream | `<build>/.claude/<thread>.jsonl`, one flat JSON object per line | the Foreman |
| the hook log | `<build>/.claude/claude_code_events.jsonl`, one JSON object per line | the event hook the framework's `init` installs in every build |
| the retrospective | `<build>/.ai/RETROSPECTIVE.md`, Markdown, one entry per finished milestone, newest first | the coding agent, in Phase 2, in its persona's Retrospective Format |

**Lifecycle stream keys read:** `event_type` (`MILESTONE_START` or `MILESTONE_END`),
`milestone_index` (int), `timestamp` (ISO 8601); on `MILESTONE_END` also `status` (str) and
`duration_seconds` (float).

**Retrospective lines read (§4.1.3):** an entry's heading, `## Milestone <N> - <title>`; its
section heading `### Assumptions & Spec Gaps`, with or without a suffix in parentheses; and, in
that section, each line that starts a declaration, `-   **What I did:**`. No other line is read.

**Hook log keys read:** `type` (`tool_use`, `tool_result`, `user_prompt_submit` or `stop`),
`timestamp` (ISO 8601); `tool_name` (str) on `tool_use` and `tool_result`; `is_error` (bool) on
`tool_result`; `foreman_session` (bool) on every record, `true` for a session the Foreman started
and `false` for any other (an architect's or a reviewer's shell inside the build); `session_id`
(str) on every record, the Claude Code session the record came from; `tool_use_id` (str) on
`tool_use` and `tool_result`, the call's id, which pairs a result with its call; `tool_input`
(object) on `tool_use`, of which only `command` (str) is read, and only on a `Bash` call; `writes`
(a list of str, absolute paths) on a `Bash` `tool_use`, the files inside the build the command
writes by name, `[]` when it writes none or cannot be parsed, read only when a `tool_result`
answers the call (§4.5); `prompt`
(str) on `user_prompt_submit`, the prompt's text, read only for the sentence
`This invocation is Phase <N>` that the Foreman writes into each phase's prompt (§4.1.2
`prompt_phase`). A background-task notice reaches its session as a prompt whose text begins
`<task-notification>`, and is never a phase.

No other key is read. A camelCase spelling (`toolName`, `isError`) is not one of these keys and
is not read. An absent `tool_name`, or one that is not a `str`, reads as `""`, and an absent
`is_error` as false. An absent
`foreman_session` reads as the build's own: builds started before the framework wrote it have no
such key. An absent `prompt`, or one without the sentence, names no phase; an absent `session_id`
pairs no `stop` with a prompt, opens no phase span and makes no unanswered call an error. An absent `tool_use_id` on a phase
session's `tool_use` leaves that phase's split unknown, and a `tool_use` that no `tool_result`
answers ends at its session's next record (§4.1.2); an absent `writes` is unknown, not none,
and shows no write (builds started before the framework wrote it have no such key); an absent or non-object
`tool_input`, or an absent `command`, is not a test run (§4.1.2). A lifecycle record without `timestamp` or `milestone_index` is
skipped (§4.1.2).
