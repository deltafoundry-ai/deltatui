# Plan: DeltaTui

**Source:** DeltaTui Contract `.contract.md` — source of truth for all prescriptions
(signatures, dataclass shapes, reader semantics, output contract, `@produces`
surfaces). This overlay carries milestone structure only; **when this overlay and the
Contract disagree on any prescriptive detail, follow the Contract.**

**Starting Number:** 1

**Global sections:** §1 + §2 + §3 + §6 + §7.1 + §8 + §9

(§5.1 read-only maps to M1 and is inherited by every later reader and screen. §5.2 is
the refresh model: its manual-`r` baseline maps to M2, its bounded interval poll to M4
(§4.7). §5.3 CLI-signature → M2. §5.4 dependency profile → M4. §7.2 is the
Project Architect's verification gate, intentionally mapped to no milestone — the coding
agent does not run it. §9 is the framework interface every reader honours.)

**Milestones:**

1. **M1 - Read-Only Data Layer (Covers Contract §4.1 + §4.1.1 + §4.1.2 + §4.1.3 + §5.1).** Author
   `delta_tui/data.py`: the read-only reader over a project's `.claude/` event streams and its `.ai/RETROSPECTIVE.md`. The two
   dataclasses `MilestoneWindow` and `MilestoneRollup` (§4.1.1, exact fields and order),
   and the readers `read_jsonl` / `resolve_event_sources` / `milestone_windows` /
   `prompt_phase` / `build_rollup` / `load_rollup` (§4.1.2) / `read_declarations` (§4.1.3), the nine names of
   `delta_tui/__init__.py`'s `__all__` (§8; its test checks MEMBERSHIP, which M3 and M4 extend,
   NEVER an exact list). `prompt_phase` reads `N` from the
   Foreman's sentence `This invocation is Phase <N>` in a record's `prompt` (§9); any other
   prompt (a `<task-notification>` notice, EVEN one that quotes the sentence; a typed prompt; no `prompt`) is NO phase (`None`). ONE private helper holds the module's only `open(`, called by `read_jsonl` and `read_declarations`; it opens
   read-only as UTF-8 with `errors="replace"` (an undecodable byte never raises); a missing file returns `[]` and any other `OSError` propagates, and an
   unparseable line (one nested too deep to parse included: NEVER a `RecursionError`) or one that is not a JSON object is skipped.
   `resolve_event_sources` returns `(lifecycle_path, cli_events_path)`, the lifecycle stream
   FIRST (NOT the hook log first), and picks the newest non-`claude_code_events.jsonl` `*.jsonl` entry (a
   directory so named included) when `thread` is `None` and raises `FileNotFoundError` on a `.claude` that is not a
   directory (absent, or a file) / missing stream, with the exact messages `.claude directory not found: <dir>`,
   `Lifecycle file not found: <path>` and `No lifecycle candidate found in <dir>`.
   A lifecycle record's keys (§9) are `event_type` (`MILESTONE_START` / `MILESTONE_END`), `milestone_index`, `timestamp`, and on an END `status` and `duration_seconds`.
   `milestone_windows` reads records in FILE order: each START first ends every open window
   (`status="interrupted"`, `duration_s=None`, end = that START's timestamp), an END closes
   its index's open window (an END for ANOTHER index closes NOTHING; `duration_s` = `float(duration_seconds)` for an int/float, NOT a
   `bool`; anything else, an int with no float (`10**400`) included, → `None`, NEVER passed through or raised), an END with no open window (an interrupted one's included) is
   discarded, a window open at the last record stays open; windows never overlap; the list is SORTED by `start` (NOT file order); an
   unparseable `timestamp` counts as absent, a naive one is UTC and a trailing `Z` is `+00:00`;
   `build_rollup(lifecycle, cli_events, now=None)` counts tool_calls / errors (a `tool_result`
   with a truthy `is_error`, never `isError` — the framework's field names, §9; PLUS a call (a `str`
   `tool_use_id` ONLY) no result answers that has a LATER record in its session (a LATER timestamp: an equal one is NOT
   later, whatever the file order), NOT one that is its session's latest NOR one with no
   `session_id`)
   / phases per window (the number of DISTINCT
   `prompt_phase` values, never a prompt count: a `None` prompt counts toward none, a retried
   phase counts once), and counts NO CLI event whose
   `foreman_session` is the JSON `false` (another session's; a missing key, `null`, `0` or `"false"` is NOT `false`: counted as
   before); `build_rollup` also fills the phase times (§4.1.2): a phase session's phase is named by its earliest
   prompt WITH a `prompt_phase` (NOT its earliest prompt); its span
   runs from its phase prompt to its LATEST record in the window, of ANY `type` (NOT its first `stop`, NOR its last); a phase prompt with no `session_id` opens NO span; a
   phase's time is the UNION of its sessions' spans; EACH phase (1 AND 2) is split into
   `pN_llm_s` / `pN_test_s`: a call is paired with its result by `tool_use_id` ONLY, NEVER by
   order (a `tool_use` without a `str` one makes THAT phase's split `None`); a call WITH a result ends at its first result; a call with no result ends at
   its session's next record (the first with a LATER timestamp); a call with no result and no next record ends at the span end; every call is clipped to the span;
   a test run is a `Bash` call whose `tool_input` `command` matches
   `TEST_COMMAND = re.compile(r"\bpytest\b(?![.-])")` (`cat pytest.ini` is NOT); intervals are
   MERGED, never summed; `other_s = duration_s` minus the four parts (a phase with no session
   adds nothing; `None` when `duration_s` is; a phase other than 1 and 2 has NO time of its own: it stays in `other_s`), the four parts summed as `timedelta`s and
   converted ONCE, `other_s` being `duration_s` minus that sum (NEVER a chain of float
   subtractions), so the five add up EXACTLY to `duration_s` (`other_s` is NEGATIVE when a Phase-1 and a Phase-2 session overlap that far: NEVER clamped to `0`). With `now` (an aware `datetime`)
   given ONLY the open window changes: MORE than `STALE_AFTER_S = 600.0` past its latest record (exactly at it is NOT stale)
   it is the `now=None` row with `activity == "(stale)"`; else `duration_s = now − start` (`now` taken no earlier than the latest record, NOR than the `START` with no record), ONLY the
   session holding the latest record (among equal timestamps the LAST in the file) runs to `now` unless that record is a `stop`, and
   `activity` names the growing cell (`P<N> LLM` / `P<N> Test` for Phases 1 and 2 ONLY / `Other`); with `now=None`
   `activity` is `""`. `read_declarations(project_dir)` gives `{index: "<count>"}` from the TOPMOST `## Milestone <N> - ` entry of
   each index (an older one is NOT read): the lines matching `^-\s+\*\*What I did:\*\*` (THREE spaces after the `-` are usual, NOT one) inside its
   `### Assumptions & Spec Gaps` section ONLY, `"0"` for none, `"?"` for an entry with NO such section, `{}` for a file missing or unreadable (NEVER a raise);
   `build_rollup(…, declarations=None)` gives the count ONLY to the LAST window of its index, once ENDED; every other row
   (running, stale, started again, no entry) is `"-"`. `load_rollup(project_dir, thread=None, now=None)` is
   the single "pull the workflow data" entry. The module never writes: its source holds ONE `open(` and NO write call (§5.1, (63)). Its tests read NOTHING outside `tests/`, `delta_tui/` and their own `tmp_path` (NEVER `scaffold/`). A new test's name repeats NO name its module (or its class) already defines: the second `def` hides the first, and §7.2 step 5 fails the build. Tests are
   fixture-backed (`tests/fixtures/sample_run/`, which comes with the template: read it,
   never write or regenerate it) and assert the fixture files are
   unchanged after `load_rollup` (read-only), the window pairing incl. the open window and an
   interrupted one (synthetic records: a tool between `START 1` and `START 2` and one inside
   window 2, then `END 2`; and the same with a later `START 1`; in both, the rows' `tool_calls`
   are `[1, 1]`), the `foreman_session` records (one window: a
   `true` `tool_use`, and a `false` `tool_use`, error `tool_result` and Phase-1 prompt (`session_id` `"x"`) → `tool_calls == 1`,
   `errors == 0`, `phases == 0`, `phase1_s` `None`; the key removed from all → `2`, `2`, `1`,
   `0.0`),
   the rollup counts (a record with only `isError: true` is not an error; a `tool_use` exactly at
   a window's `START` and one at its `END` both count; a Phase-1 prompt counts as a phase, a `stop` and a
   successful `tool_result` count nowhere; `12:00:30+02:00` is inside a `10:00Z`–`10:01Z`
   window and `10:00:30+02:00` is not), the phases (`prompt_phase` → `1`/`2`/`3` from the
   sentence, `None` for a notice (also one holding `This invocation is Phase 2`), a typed prompt (`Phase 2 next` too) and no `prompt`; one window holding Phase 1
   (`a`), a notice (`a`), Phase 1 (`b`, a retry), Phase 2 (`c`) and a no-`prompt` prompt →
   `phases == 2`), the phase times (§7.1's twelve cases: a notice's turn and a retry; the
   merged split `65.0`/`30.0`/`17.0`/`30.0` and `other_s == 43.0`; two overlapping test runs → their union; no `tool_use_id` → `None`; a
   call with no result ending at the next record (`errors == 1`), and one with no later record
   (`errors == 0`), and two with no `session_id` (`errors == 0`); the live row at `now` 50 and 60, stale
   past the cap, the activity names, and `other_s` growing between phases; fractional seconds still
   giving `other_s == 0.0`; `now` before the latest record giving `duration_s == 30.0`; what
   is a test run, a non-object `tool_input` (`null`, `"ls"`) being other tool time; a typed prompt before the phase prompt → `phase1_s == 55.0`), a `"not-a-time"`
   timestamp (that START gives no window; a CLI event so stamped is counted in no row), an
   END alone giving no window, an END `duration_seconds` of `"12.5"` / `true` / `null` / a list → `None`
   (its `status` kept) and `7` → `7.0`, `START 1`, `START 2`, `END 2`, `END 1` giving 1 interrupted at
   `START 2` and 2 complete (the late `END 1` discarded),
   `read_jsonl` raising `OSError` on a directory, the resolver's tuple (second element
   `.claude/claude_code_events.jsonl`, with and without a `thread`), the
   `thread=None` newest lifecycle pick though the hook log is newer still and a named `thread` read when another stream is newer, the
   three `FileNotFoundError` messages (a `.claude` regular
   file gives the first, with `thread=None` and `thread="t"`), and undecodable bytes (no raise; a non-JSON
   line skipped; inside a string, `U+FFFD`). Each carried case is a test of every clause it states.
   *Carry:* §7.1 [Data layer] (53)–(64), (77)–(79); §7.1 [The phase times] (1)–(6), (85); §7.1 [The open row on the clock] (7)–(12)
   `@produces: DeltaTui/data.models` `@produces: DeltaTui/data.readers` `@produces: DeltaTui/data.declarations`

2. **M2 - Rollup App (Covers Contract §4.2 + §4.2.1 + §4.2.2 + §5.2 + §5.3).** Author
   `delta_tui/app.py`: the Textual app's first screen and its entry point. `RollupScreen(Screen)` with `BINDINGS = [("r","refresh",…),
   ("q","app.quit",…)]`, a `#rollup` `DataTable` (`cursor_type="none"` — inert summary, no
   select-cursor per §4.7; columns `M# / Status / Duration / Tools /
   Errors / Decl / P1 LLM / P1 Test / P2 LLM / P2 Test / Other`; `Decl` is `declarations` as it is, NEVER re-counted in the app — NO `Phases`, `P1`, `P2` or `Model`
   column), `_load` that clears + calls
   `load_rollup(…, now=datetime.now(timezone.utc))` (the CURRENT time, on every load) + adds one
   row per `MilestoneRollup` (status cell, a `Text` like the error row's: `status`, else `activity`, else `(open)`; a `None`
   duration → `-`, set duration → `"{:.1f}s"`, an open window's included; `p1_llm_s`,
   `p1_test_s`, `p2_llm_s`, `p2_test_s`, `other_s` `None` → `-`, else `"{:.0f}s"`; an
   `OSError` (`FileNotFoundError` included) degrades to ONE explanatory row with the exact eleven-cell layout
   `table.add_row("-", Text(str(exc)), "-", "-", "-", "-", "-", "-", "-", "-", "-")` — the message as a
   `rich.text.Text` in the `Status` column (NEVER a plain `str`, which Textual parses as markup:
   a path holding `[/x]` would crash), `-` in the other ten — never a crash) + puts the view BACK where it was on BOTH axes (`clear()` sends it to the top left: capture `scroll_target_x` / `scroll_target_y` BEFORE it, then
   `scroll_to(x, y, animate=False, immediate=True)` after the rows, the error row included), and
   `action_refresh` that re-reads by calling `_load` — the manual `r` force-refresh
   baseline (the bounded interval poll is layered on in M4, §4.7). `DeltaTuiApp(App)`
   (`TITLE = "Delta TUI"`) pushes a single `RollupScreen`. `parse_arguments(argv)` (`prog="deltatui"`) with
   `--project` (default `"."`, changed to `None` in M3) and `--thread`, with help `open this project's
   rollup directly (default: browse)` / `named thread stream`; `build_app(argv)`;
   sync `main(argv) -> int`
   (`build_app(argv).run()` then `return 0`) with `if __name__ == "__main__":
   sys.exit(main())` — sync because the body awaits nothing (§5.3), NOT `async def main`.
   Its tests read NOTHING outside `tests/`, `delta_tui/` and their own `tmp_path` (NEVER `scaffold/`). A new test's name repeats NO name its module (or its class) already defines: the second `def` hides the first, and §7.2 step 5 fails the build. Tests are headless via `async with app.run_test() as pilot`: mounted row_count equals
   the fixture window count; `await pilot.press("r")` leaves the table populated
   (idempotent read), and an `END` appended after mount shows in its row after `r`, as does a retrospective entry written after mount in `Decl` (`-`, then `?` with no section, then `1`); a `.claude`-less `tmp_path` yields the explanatory row, not a crash, and once
   the stream appears `r` shows its windows (the row gone);
   the interrupted window's row ((69)'s records) shows `interrupted` / `-`; an `END` with
   `duration_seconds` `"12.5"` renders `-`, not a crash; `TITLE == "Delta TUI"`;
   the eleven column labels, and the fixture's first row `1` / `complete` / `42.5s` / `2` / `2` / `3` /
   `0s` / `0s` / `-` / `-` / `42s`; a spy on `load_rollup` sees a `now` between a time taken
   before mount and one after, on mount AND on `r` (mount's load the spy's FIRST, `r`'s its LAST; NEVER a count of loads, which M4's poll can raise); given `now` 50.4 s after an open window's
   `START` (Phase 1 at 0, an unanswered pytest at 30) the row is `1` / `P1 Test` / `50.4s` /
   `1` / `0` / `-` / `30s` / `20s` / `-` / `-` / `0s`;
   `q` is checked by spying `App.action_quit` (NOT the exit status, which cannot tell `quit`
   from `app.quit`). Each carried case is a test of every clause it states.
   *Carry:* §7.1 [App] (65)–(73), (82), (83)
   `@produces: DeltaTui/app.rollup_screen` `@produces: DeltaTui/app.entry`

3. **M3 - Project Browser (Covers Contract §4.3 + §4.4).** Extend `delta_tui/data.py`
   with read-only build-workspace discovery: the `ProjectInfo` dataclass (§4.3, exact
   fields) + `list_projects(root)` — one entry per immediate subdir of `root` that
   holds a `.claude/`, sorted by newest `.claude/*.jsonl` mtime DESCENDING, ties by `name`,
   `milestones`/`latest_status` filled from `load_rollup`, a non-`.claude` subdir (or one
   whose `stat` fails) skipped, any `OSError` reading ONE project (a `stat` included) degrading that project only to
   `0`/`""` (the others still list; never the empty-root row), `modified = 0.0` for a `.claude/`
   with no `*.jsonl` (it sorts last), never writing; `delta_tui/__init__.py` adds `ProjectInfo` and
   `list_projects` to `__all__` (§8). Extend
   `delta_tui/app.py` with `SelectionScreen(Screen)` — the new default view: a
   `#projects` `DataTable` (`cursor_type="row"` — rows drill in per §4.7; columns
   `Project / Milestones / Status`), `_load` that captures `cursor_coordinate`,
   clears + `list_projects` + one row per `ProjectInfo` keyed on `name` (`Text(name)`; status cell, a `Text`:
   `latest_status`, else `(open)` if `milestones > 0`, else `(none)`), then re-seats it with
   the module-level `_restore_cursor(table, prev: Coordinate | None, key: str | None = None)` (on the row
   keyed `key`, the project that was under the cursor, wherever it now sorts; that project gone → `prev`'s row, clamped; `None`
   leaves it; set by `table.set_reactive(DataTable.cursor_coordinate, …)` + `table.refresh()`, NEVER by assignment, whose watcher scrolls the view to the cursor later), and puts the view BACK on both axes as the rollup does (the cursor set to `(0, 0)` the same way BEFORE `clear()`, which assigns it; a cursor row that was in view is kept in view, one that was not NEVER pulls the view) (empty root →
   one `Text(f"(no projects under {self.root})")` row: the path, never the text `<root>`; a root that
   cannot be listed → one `Text(f"(cannot list {self.root})")` row; each a `Text`, NEVER a plain `str`),
   `on_mount`'s one `set_interval(interval, self._load)` iff `interval > 0`, `("r",refresh)`, and
   `on_data_table_row_selected` → `push_screen(RollupScreen(info.path, …))`; a keyless row
   (the empty-root row) selects nothing; `RollupScreen` gains `("escape","back","Back")` →
   `app.pop_screen()`, with `check_action` returning `False` for `back` unless a
   `SelectionScreen` is on the screen stack and `True` for every other action (project mode: hidden, `escape` does nothing). Entry
   extends §4.2.2: `parse_arguments` gains `--root` (default the string `"."`, no `type`;
   `build_app` wraps it in `Path`) and
   `--refresh-interval` (default `1.0`; the tests pass `0`), with help `directory of projects to
   browse (default: .)` / `seconds between automatic reloads; 0 disables (default: 1.0)`, and changes the `--project`
   default `"."`→`None`; `DeltaTuiApp` and `RollupScreen` gain `refresh_interval`, which
   `build_app` passes in both modes; `DeltaTuiApp` gains `root` and keeps `**kwargs` (passed
   to `App.__init__`); `build_app` opens on
   `RollupScreen` when `--project` is given, else `SelectionScreen(root)`. Its tests read NOTHING outside `tests/`, `delta_tui/` and their own `tmp_path` (NEVER `scaffold/`). A new test's name repeats NO name its module (or its class) already defines: the second `def` hides the first, and §7.2 step 5 fails the build. Tests
   (fixture `tests/fixtures/sample_root/`, ≥2 project dirs): `list_projects` returns
   both newest-first with filled counts (`alpha` 2 / `complete`, `beta` 1 / `""`; the order on a
   `tmp_path` copy whose streams `os.utime` dates, never the fixtures), skips a non-`.claude` subdir, leaves fixtures
   unchanged; a `chmod 000` subdir holding a `.claude/` is skipped and `alpha`, `beta` still
   list; projects created `zeta`, `beta`, `alpha`, `gamma` with one shared mtime list
   `alpha`, `beta`, `gamma`, `zeta`; a `.claude/` with no JSONL gives `modified == 0.0`, `milestones == 0` and sorts
   last; `modified` is the newest of three streams' mtimes, each in turn the newest, and a newer `settings.json` moves it NOT; an `END` `duration_seconds` of `1e400` lists, raising nothing;
   `SelectionScreen(root)` and `RollupScreen(path)` default `refresh_interval` to `1.0`;
   `DeltaTuiApp(root=Path("."), ansi_color=True)` holds `ansi_color` true; `--help` prints `usage: deltatui ` and all
   four flags, each with its help text; pilot mounts the browser (one row per project; the empty-root row's cell equals
   `f"(no projects under {tmp_path})"`), `enter` pushes a
   `RollupScreen`, and `enter` on the empty-root row stays on the `SelectionScreen`; the cursor stays on its project when `r` moves it up or down past another, and sits at its old row, clamped, once it is gone; an interval test polls the ACTIVE browser (a covered one's pause is M4's, §4.7); `enter` on a
   project off the first row then `escape` returns to the SAME browser, cursor on that project, and in project mode `escape`
   stays on the rollup; the status cell is `(open)` for `beta`, `(none)` for a stream-less
   project, `complete` for `alpha`; `latest_status` is the LAST window's (`START 1`,
   `START 2` → `""`; then `END 2` → `complete`), NOT the first's; a project
   whose lifecycle stream cannot be read (a directory `gamma-thread.jsonl`) lists as `0` / `(none)` beside the others, and its rollup
   shows one explanatory row; a missing `--root` shows the `(cannot list …)` row. Each carried
   case is a test of every clause it states.
   *Carry:* §7.1 [Project discovery] (13)–(20), (80); §7.1 [Selection screen] (21)–(29), (84)
   `@produces: DeltaTui/data.discovery` `@produces: DeltaTui/app.selection_screen`

4. **M4 - Feed Screen + Auto-Refresh (Covers Contract §4.5 + §4.6 + §4.7 + §5.4).**
   Add the read-only feed readers to `delta_tui/data.py`: the
   `FollowEvent` dataclass (§4.5, exact fields and order) + `attribute_milestone` (the first window in start order
   with `start <= ts <= end`, whatever order the list comes in: it SORTS) + `build_feed` (chronological merge — milestone start/end
   carrying the record's OWN `milestone_index` (never `attribute_milestone`; an END labelled with its `status` if a `str`, else `""`), `tool_use`→tool labelled with its `tool_name` (never
   `toolName`, §9; one that is not a `str` → `""`), error `tool_result`→`is_error` tool labelled with ITS `tool_name`,
   while a SUCCESSFUL `tool_result` emits NO `tool`; the EARLIEST result answering a `tool_use` whose `writes` lists a `str` path → ONE `write` (label: the NON-EMPTY basenames of its `str` paths ONLY, `", "`-joined; an empty basename (`""`, `"/"`) names nothing, and none left → NO write; NEVER one per result), ONLY on a result (NO result → NO write), `user_prompt_submit`→prompt with
   `phase = prompt_phase(record)` (M1) — a prompt whose `prompt_phase` is `None` (a notice, a
   typed prompt) emits NOTHING, and there is NO ordinal and NO cap — and `stop`→stop ONLY as the
   first `stop` of a phase prompt's `session_id` after it (every other `stop` with a `session_id`
   emits NOTHING; one with none emits `stop`); CLI records in `ts` order, file order among ties;
   sorted by `ts`; a CLI event whose `foreman_session` is `false` emits NOTHING, a missing key is
   kept) + `load_feed`, the four added to `delta_tui/__init__.py`'s `__all__` (§8).
   Extend `delta_tui/app.py` with `FeedScreen(Screen)`: a `#feed` `DataTable` (`cursor_type="none"`;
   columns `Time / M# / Event`; the `Event` cell a `Text` whatever the kind, NEVER a plain `str`; a `write` renders `✎ <label>`), a `self._seen` cursor that NEVER decreases
   (`max` of itself and the new length: a stream that shrinks and regrows appends no row twice), `_load` that APPENDS ONLY events past
   `_seen` (never `clear()`s — append-only so scroll survives; `Time` is LOCAL time, `event.ts.astimezone()` (NOT the record's own offset, NOT UTC; a test that reads it fixes `TZ` to `Asia/Kolkata` with `time.tzset()`); per-kind labels, a prompt
   `↓ Phase n · <name>` with `PHASE_NAMES = {1: "Implement", 2: "Retrospective"}` and `↓ Phase n`
   for an unnamed `n`; follows its
   bottom: reads `is_vertical_scroll_end` BEFORE appending and, if true, `scroll_end(animate=False)`
   after, so a view scrolled up is NOT moved by an append;
   `OSError` (`FileNotFoundError` included)→one explanatory row (its message a `Text`), appended ONCE per run of failing loads — a
   success ends the run, the next failure appends one again), `("r",refresh)` + `("escape",
   "app.pop_screen")`, pushed from `RollupScreen`'s new `("f","feed")` binding, placed BEFORE
   `escape` (`RollupScreen.BINDINGS`: `r`, `q`, `f`, `escape`).
   Auto-refresh (§4.7): `--refresh-interval` is M3's (do NOT add it again; `0`=manual-only),
   and `FeedScreen` takes it too (`FeedScreen(project_dir)` defaults `refresh_interval` to `1.0`); `RollupScreen` and `FeedScreen` call
   `set_interval(interval, self._load)` in `on_mount` iff `interval > 0` (same `_load`
   as `r`); `SelectionScreen`'s timer is M3's (do NOT add a second); EACH screen keeps its
   `Timer` and PAUSES it while another screen is pushed over it (`ScreenSuspend`), resuming it
   when active again (`ScreenResume`), so a covered screen re-reads NOTHING; `main` stays sync. §5.4:
   the sole runtime dep stays `textual` — NO watchdog/inotify/async-IO dependency. Its tests read NOTHING outside `tests/`, `delta_tui/` and their own `tmp_path` (NEVER `scaffold/`). A new test's name repeats NO name its module (or its class) already defines: the second `def` hides the first, and §7.2 step 5 fails the build. Tests
   (`tests/test_data.py`, `tests/test_app.py`):
   `build_feed` on `sample_run` (error emits `is_error`, read-only) and on synthetic records
   (`sample_run` has neither: a success `tool_result` emits no `tool`; §7.1 (31)'s `writes` records → `tool`, then `write` only when a result answers; §7.1's phase records:
   Phase 1 (`a`), tool, stop, notice, tool, stop, Phase 2 (`b`), stop → prompt 1, tool, stop,
   tool, prompt 2, stop; Phase 1, notice, stop in one session → prompt, stop; a session with no
   phase prompt → no stop; no `prompt` or a typed one → nothing; on §7.1's interrupted records the tool event inside
   window 2 is `M2`, `START 2`'s event is `M2`, and a `tool_use` at `START 2`'s instant is `M1`, as is one at `START 1`'s; a `"not-a-time"` CLI event, and a lifecycle record §4.1.2 skips, emit
   nothing; M1's `foreman_session` records plus a `false` `stop` with no `session_id` → only the `true` `tool`, and with
   the key removed from all → all five events); a `tool_use` label is its `tool_name` and a `toolName`-only
   record, `tool_use` or error `tool_result`, gets `""`; the one `sample_run` error event is labelled `Edit`); feed pilot (row per
   event, `r` with no change appends nothing, Phases 1, 2, 3 render `↓ Phase 1 · Implement`,
   `↓ Phase 2 · Retrospective`, `↓ Phase 3`, `f` from
   rollup pushes the feed; a stream that SHRINKS (hook log emptied, then `r`) removes NO row;
   `__all__` names NO screen class (§8); error row: no `.claude` → 1 row after mount and after
   two more `r`; the stream appears → 1 + one per event; fail, succeed, fail twice →
   1 + events + 1; a lifecycle stream that cannot be read → 1 row, not a crash; on more rows than
   fit, after `pilot.pause()` and once `scroll_y == scroll_target_y`: mounted at `max_scroll_y > 0`, an append + `r` at the new bottom, after
   `up` an append + `r` leaves `scroll_y`, after `ctrl+end` it follows again);
   auto-refresh (`--refresh-interval 0` → no timer + manual
   `r` works; positive → exactly one `set_interval` wired to `_load` on EACH screen; read-only
   holds under interval refresh: a rollup, a feed and a browser, each at a positive interval over
   a `tmp_path` COPY of its fixture, leave every file's bytes AND `st_mtime_ns` unchanged); the
   source of `app.py` + `data.py` names NO `watchdog` / `inotify` / `threading`; cursor-affordance
   criterion (§4.7) — a select-cursor shows ONLY where a row is actionable:
   `SelectionScreen` `#projects` is `cursor_type="row"` (drills in) and PRESERVES the
   cursor across `_load` (move off row 0, `_load` tick, stays put — NOT snapped to 0;
   stale index clamps) via M3's `_restore_cursor` (do NOT redefine it); `RollupScreen`
   `#rollup` is `cursor_type="none"` (inert summary, no misleading cursor), and so is
   `FeedScreen` `#feed` (inert read-out; append-only, never `clear()`s). Each carried case is a
   test of every clause it states.
   *Carry:* §7.1 [Feed data] (30)–(38), (81); §7.1 [The framework's field names] (74)–(76); §7.1 [Feed screen] (39)–(47); §7.1 [Auto-refresh] (48)–(52)
   `@produces: DeltaTui/data.feed` `@produces: DeltaTui/app.feed_screen` `@produces: DeltaTui/app.auto_refresh`
