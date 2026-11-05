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
agent does not run it. §9 is the factory interface every reader honours.)

**Milestones:**

1. **M1 - Read-Only Data Layer (Covers Contract §4.1 + §4.1.1 + §4.1.2 + §5.1).** Author
   `delta_tui/data.py`: the read-only reader over a project's `.claude/` event streams. The two
   dataclasses `MilestoneWindow` and `MilestoneRollup` (§4.1.1, exact fields and order),
   and the readers `read_jsonl` / `resolve_event_sources` / `milestone_windows` /
   `build_rollup` / `load_rollup` (§4.1.2). `read_jsonl` is the sole file-open and opens
   read-only as UTF-8 with `errors="replace"` (an undecodable byte never raises); a missing file returns `[]` and any other `OSError` propagates, and an
   unparseable line or one that is not a JSON object is skipped.
   `resolve_event_sources` picks the newest non-`claude_code_events.jsonl` `*.jsonl` entry (a
   directory so named included) when `thread` is `None` and raises `FileNotFoundError` on a `.claude` that is not a
   directory (absent, or a file) / missing stream, with the exact messages `.claude directory not found: <dir>`,
   `Lifecycle file not found: <path>` and `No lifecycle candidate found in <dir>`.
   `milestone_windows` reads records in FILE order: each START first ends every open window
   (`status="interrupted"`, `duration_s=None`, end = that START's timestamp), an END closes
   its index's open window, an END with no open window (an interrupted one's included) is
   discarded, a window open at the last record stays open; windows never overlap; an
   unparseable `timestamp` counts as absent;
   `build_rollup` counts tool_calls / errors (a `tool_result` with a truthy `is_error`, never
   `isError` — the factory's field names, §9) / phases per window, and counts NO CLI event whose
   `foreman_session` is `false` (another session's; a missing key is NOT `false`: counted as
   before); `load_rollup` is the
   single "pull the workflow data" entry. The module never writes. Tests are
   fixture-backed (`tests/fixtures/sample_run/`, which comes with the template: read it,
   never write or regenerate it) and assert the fixture files are
   unchanged after `load_rollup` (read-only), the window pairing incl. the open window and an
   interrupted one (synthetic records, both a later START of another index and of the same;
   in both, each rollup row has `tool_calls == 1`), the `foreman_session` records (one window: a
   `true` `tool_use`, and a `false` `tool_use`, error `tool_result` and prompt → `tool_calls == 1`,
   `errors == 0`, `phases == 0`; the key removed from all → `2`, `1`, `1`),
   the rollup counts (a record with only `isError: true` is not an error), a `"not-a-time"`
   timestamp (that START gives no window; a CLI event so stamped is counted in no row), an
   END alone giving no window, `START 1`, `START 2`, `END 2`, `END 1` giving 1 interrupted at
   `START 2` and 2 complete (the late `END 1` discarded),
   `read_jsonl` raising `OSError` on a directory, the
   `thread=None` newest-file pick, the three `FileNotFoundError` messages (a `.claude` regular
   file gives the first, with and without a thread), and undecodable bytes (no raise; a non-JSON
   line skipped; inside a string, `U+FFFD`).
   `@produces: DeltaTui/data.models` `@produces: DeltaTui/data.readers`

2. **M2 - Rollup App (Covers Contract §4.2 + §4.2.1 + §4.2.2 + §5.2 + §5.3).** Author
   `delta_tui/app.py`: the Textual app's first screen and its entry point. `RollupScreen(Screen)` with `BINDINGS = [("r","refresh",…),
   ("q","app.quit",…)]`, a `#rollup` `DataTable` (`cursor_type="none"` — inert summary, no
   select-cursor per §4.7; columns `M# / Status / Duration / Tools /
   Errors / Phases`), `_load` that clears + calls `load_rollup` + adds one row per
   `MilestoneRollup` (open window → `(open)` / `-`, any other `None` duration → `-`, set
   duration → `"{:.1f}s"`; an
   `OSError` (`FileNotFoundError` included) degrades to ONE explanatory row with the exact six-cell layout
   `table.add_row("-", str(exc), "-", "-", "-", "-")` — `str(exc)` in the `Status`
   column, `-` in the other five — never a crash), and
   `action_refresh` that re-reads by calling `_load` — the manual `r` force-refresh
   baseline (the bounded interval poll is layered on in M4, §4.7). `DeltaTuiApp(App)`
   (`TITLE = "Delta TUI"`) pushes a single `RollupScreen`. `parse_arguments(argv)` with
   `--project` (default `"."`, changed to `None` in M3) and `--thread`; `build_app(argv)`;
   sync `main(argv) -> int`
   (`build_app(argv).run()` then `return 0`) with `if __name__ == "__main__":
   sys.exit(main())` — sync because the body awaits nothing (§5.3), NOT `async def main`.
   Tests are headless via `async with app.run_test() as pilot`: mounted row_count equals
   the fixture window count; `await pilot.press("r")` leaves the table populated
   (idempotent read), and an `END` appended after mount shows in its row after `r`; a `.claude`-less `tmp_path` yields the explanatory row, not a crash;
   the interrupted window's row (§7.1's records) shows `interrupted` / `-`;
   `q` is checked by spying `App.action_quit` (NOT the exit status, which cannot tell `quit`
   from `app.quit`).
   `@produces: DeltaTui/app.rollup_screen` `@produces: DeltaTui/app.entry`

3. **M3 - Project Browser (Covers Contract §4.3 + §4.4).** Extend `delta_tui/data.py`
   with read-only build-workspace discovery: the `ProjectInfo` dataclass (§4.3, exact
   fields) + `list_projects(root)` — one entry per immediate subdir of `root` that
   holds a `.claude/`, sorted by newest `.claude/*.jsonl` mtime DESCENDING, ties by `name`,
   `milestones`/`latest_status` filled from `load_rollup`, a non-`.claude` subdir (or one
   whose `stat` fails) skipped, any `OSError` reading ONE project (a `stat` included) degrading that project only to
   `0`/`""` (the others still list; never the empty-root row), `modified = 0.0` for a `.claude/`
   with no `*.jsonl` (it sorts last), never writing. Extend
   `delta_tui/app.py` with `SelectionScreen(Screen)` — the new default view: a
   `#projects` `DataTable` (`cursor_type="row"` — rows drill in per §4.7; columns
   `Project / Milestones / Status`), `_load` that captures `cursor_coordinate`,
   clears + `list_projects` + one row per `ProjectInfo` keyed on `name` (status cell:
   `latest_status`, else `(open)` if `milestones > 0`, else `(none)`), then re-seats it with
   the module-level `_restore_cursor(table, prev: Coordinate | None)` (row clamped; `None`
   leaves it) (empty root →
   one `f"(no projects under {self.root})"` row: the path, never the text `<root>`; a root that
   cannot be listed → one `f"(cannot list {self.root})"` row),
   `on_mount`'s one `set_interval(interval, self._load)` iff `interval > 0`, `("r",refresh)`, and
   `on_data_table_row_selected` → `push_screen(RollupScreen(info.path, …))`; a keyless row
   (the empty-root row) selects nothing; `RollupScreen` gains `("escape","back","Back")` →
   `app.pop_screen()`, with `check_action` returning `False` for `back` unless a
   `SelectionScreen` is on the screen stack and `True` for every other action (project mode: hidden, `escape` does nothing). Entry
   extends §4.2.2: `parse_arguments` gains `--root` (default the string `"."`, no `type`;
   `build_app` wraps it in `Path`) and
   `--refresh-interval` (default `2.0`; the tests pass `0`) and changes the `--project`
   default `"."`→`None`; `DeltaTuiApp` and `RollupScreen` gain `refresh_interval`, which
   `build_app` passes in both modes; `DeltaTuiApp` gains `root` and keeps `**kwargs` (passed
   to `App.__init__`); `build_app` opens on
   `RollupScreen` when `--project` is given, else `SelectionScreen(root)`. Tests
   (fixture `tests/fixtures/sample_root/`, ≥2 project dirs): `list_projects` returns
   both newest-first with filled counts, skips a non-`.claude` subdir, leaves fixtures
   unchanged; a `chmod 000` subdir holding a `.claude/` is skipped and `alpha`, `beta` still
   list; projects created `zeta`, `beta`, `alpha`, `gamma` with one shared mtime list
   `alpha`, `beta`, `gamma`, `zeta`; a `.claude/` with no JSONL gives `modified == 0.0`, `milestones == 0` and sorts
   last; pilot mounts the browser (one row per project; the empty-root row's cell equals
   `f"(no projects under {tmp_path})"`), `enter` pushes a
   `RollupScreen`, and `enter` on the empty-root row stays on the `SelectionScreen`; `enter` then
   `escape` returns to the same browser, cursor on that project, and in project mode `escape`
   stays on the rollup; the status cell is `(open)` for `beta`, `(none)` for a stream-less
   project, `complete` for `alpha`; a project
   whose lifecycle stream cannot be read lists as `0` / `(none)` beside the others, and its rollup
   shows one explanatory row; a missing `--root` shows the `(cannot list …)` row.
   `@produces: DeltaTui/data.discovery` `@produces: DeltaTui/app.selection_screen`

4. **M4 - Feed Screen + Auto-Refresh (Covers Contract §4.5 + §4.6 + §4.7 + §5.4).**
   Add the read-only feed readers to `delta_tui/data.py`: the
   `FollowEvent` dataclass (§4.5) + `attribute_milestone` (the first window in start order
   with `start <= ts <= end`) + `build_feed` (chronological merge — milestone start/end
   carrying the record's OWN `milestone_index` (never `attribute_milestone`), `tool_use`→tool labelled with its `tool_name` (never
   `toolName`, §9), error `tool_result`→`is_error` tool labelled with ITS `tool_name`,
   while a SUCCESSFUL `tool_result` emits NOTHING, `user_prompt_submit`→prompt with
   per-milestone ordinal capped at 3 as `phase`, stop; sorted by `ts`; a CLI event whose
   `foreman_session` is `false` emits NOTHING and takes no ordinal, a missing key is kept) +
   `load_feed`.
   Extend `delta_tui/app.py` with `FeedScreen(Screen)`: a `#feed` `DataTable` (`cursor_type="none"`;
   columns `Time / M# / Event`), a `self._seen` cursor, `_load` that APPENDS ONLY events past
   `_seen` (never `clear()`s — append-only so scroll survives; per-kind labels; follows its
   bottom: reads `is_vertical_scroll_end` BEFORE appending and, if true, `scroll_end(animate=False)`
   after, so a view scrolled up is NOT moved by an append;
   `OSError` (`FileNotFoundError` included)→one explanatory row, appended ONCE per run of failing loads — a
   success ends the run, the next failure appends one again), `("r",refresh)` + `("escape",
   "app.pop_screen")`, pushed from `RollupScreen`'s new `("f","feed")` binding.
   Auto-refresh (§4.7): `--refresh-interval` is M3's (do NOT add it again; `0`=manual-only),
   and `FeedScreen` takes it too; `RollupScreen` and `FeedScreen` call
   `set_interval(interval, self._load)` in `on_mount` iff `interval > 0` (same `_load`
   as `r`); `SelectionScreen`'s timer is M3's (do NOT add a second); `main` stays sync. §5.4:
   the sole runtime dep stays `textual` — NO watchdog/inotify/async-IO dependency. Tests
   (`tests/test_data.py`, `tests/test_app.py`):
   `build_feed` on `sample_run` (error emits `is_error`, read-only) and on synthetic records
   (`sample_run` has neither: a success `tool_result` emits nothing; four prompts in one
   window → `phase` `[1, 2, 3, 3]`; on §7.1's interrupted records the tool event inside
   window 2 is `M2`, `START 2`'s event is `M2`, and a `tool_use` at `START 2`'s instant is `M1`; a `"not-a-time"` CLI event emits
   nothing; M1's `foreman_session` records plus a `false` stop → only the `true` `tool`, and with
   the key removed from all → all five events); a `tool_use` label is its `tool_name` and a `toolName`-only
   record, `tool_use` or error `tool_result`, gets `""`; the one `sample_run` error event is labelled `Edit`); feed pilot (row per
   event, `r` with no change appends nothing, `f` from
   rollup pushes the feed; error row: no `.claude` → 1 row after mount and after
   two more `r`; the stream appears → 1 + one per event; fail, succeed, fail twice →
   1 + events + 1; a lifecycle stream that cannot be read → 1 row, not a crash; on more rows than
   fit, after `pilot.pause()`: mounted at `max_scroll_y > 0`, an append + `r` at the new bottom, after
   `up` an append + `r` leaves `scroll_y`, after `ctrl+end` it follows again);
   auto-refresh (`--refresh-interval 0` → no timer + manual
   `r` works; positive → exactly one `set_interval` wired to `_load` on EACH screen); cursor-affordance
   criterion (§4.7) — a select-cursor shows ONLY where a row is actionable:
   `SelectionScreen` `#projects` is `cursor_type="row"` (drills in) and PRESERVES the
   cursor across `_load` (move off row 0, `_load` tick, stays put — NOT snapped to 0;
   stale index clamps) via M3's `_restore_cursor` (do NOT redefine it); `RollupScreen`
   `#rollup` is `cursor_type="none"` (inert summary, no misleading cursor), and so is
   `FeedScreen` `#feed` (inert read-out; append-only, never `clear()`s).
   `@produces: DeltaTui/data.feed` `@produces: DeltaTui/app.feed_screen` `@produces: DeltaTui/app.auto_refresh`
