# deltatui

A **read-only terminal UI** for Directive Loop builds. It reads each build's `.claude/` event
streams (the Foreman's milestone-lifecycle JSONL and the hook log `claude_code_events.jsonl`) and
its retrospective, `.ai/RETROSPECTIVE.md`, and shows three screens:

- **Browser:** the builds under a root, most recently active first, with each one's milestone
  count and latest status.
- **Rollup:** one build's milestones: status, duration, tool calls, errors and declarations, then
  where the time went. `Decl` counts the places where the coding agent found the milestone silent
  and chose for itself, from its retrospective entry: `0` means it declared none, `-` that there
  is no entry to count yet, and `?` that the entry lacks the section that would say. Each phase is split into `LLM` time (the session in no tool call: the model's
  turns and Claude Code's own work) and `Test` time (Bash calls that run pytest): `P1 LLM`,
  `P1 Test`, `P2 LLM`, `P2 Test`. `Other` is the rest of the duration: other tool calls, and
  the time between phases. Overlapping calls count once, so a row's five times add up to its
  duration; if two runs of one milestone overlapped, `Other` can be negative. A call that never got a result (a refused command, say) ends at its session's next
  record and counts as an error. The running milestone's row runs on the clock: its duration
  and the cell of the running activity grow each second, and its status names that cell
  (`P1 LLM`, `P1 Test`, `P2 LLM`, `P2 Test` or `Other`), or reads `(stale)` once nothing has
  been written for 10 minutes. A build made before the framework recorded each call's
  `tool_use_id` shows `-` for the split.
- **Feed:** one build's events in time order: milestone starts and ends, tool calls, failed tool
  calls, and each Foreman phase's start (`↓ Phase 1 · Implement`, `↓ Phase 2 · Retrospective`)
  and end (`stop`). A shell command that wrote files in the build shows them once its call has
  run (`✎ test_x.py, conftest.py`); a call that never ran shows no write. A background-task
  notice shows nothing. Each event's time is in your local time zone. The feed opens on the
  newest event and follows new ones at the bottom; once you scroll up, it holds still until you
  scroll back down.

The screen in view re-reads when you press `r` and every second by default; a screen another
covers waits until you return to it. It never writes and never controls a build. A stream that is missing or cannot be read does not crash a screen: the rollup and the
feed show one explanatory row, and the browser lists that build with no milestones.
A retrospective that is missing or cannot be read shows `-` in every `Decl` cell.

## Run

Requires Python 3.11 or later.

```bash
python3.11 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/deltatui --root /path/to/framework/data      # the browser over every build there
.venv/bin/deltatui --project /path/to/a/build          # one build's rollup
.venv/bin/deltatui --project /path/to/a/build --thread <thread-id>   # a specific lifecycle stream
.venv/bin/deltatui --root /path/to/framework/data --refresh-interval 0   # refresh on `r` only
```

`--root` defaults to `.`, and `--refresh-interval` to `1.0` seconds. A thread id is the name of
a lifecycle stream under the build's `.claude/`, without `.jsonl`; without `--thread`, the newest
stream is read.

Keys: `enter` open a build (browser) · `f` its feed (rollup) · `escape` back (feed, and a rollup
opened from the browser) · `r` refresh · `q` quit.

## Layout

```
delta_tui/__init__.py   # exports the data models and readers
delta_tui/data.py       # read-only readers: the rollup, declarations, build discovery, the event feed
delta_tui/app.py        # the Textual app: browser, rollup and feed screens, the refresh model
tests/                  # fixture-backed data tests and headless pilot tests
scaffold/tui/           # the template a build starts from, its test fixtures included
.ai/_directives/        # the directive this release was built from
```

Run the suite with `.venv/bin/pytest`.

## How it is built

The framework builds this project from its directive: the front door
`.ai/_directives/DeltaTui.md`, the contract `DeltaTui.contract.md` (the source of truth) and
`DeltaTui.golden.md` (the milestone structure). The contract's §9 lists every item it reads from
a framework build.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
