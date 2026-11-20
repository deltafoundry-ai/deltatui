# delta-tui

A **read-only terminal UI** for Phoenix Factory builds. It reads each build's `.claude/` event
streams (the Foreman's milestone-lifecycle JSONL and the hook log `claude_code_events.jsonl`) and
shows three screens:

- **Browser:** the builds under a root, most recently active first, with each one's milestone
  count and latest status.
- **Rollup:** one build's milestones: status, duration, tool calls and errors, then the time
  each milestone spent in Phase 1 (`P1`) and Phase 2 (`P2`), with Phase 1 split into test runs
  (Bash calls that run pytest), other tool calls and model time. Overlapping calls count once,
  so the three parts add up to Phase 1. A build made before the factory recorded each call's
  `tool_use_id` shows `-` for the split.
- **Feed:** one build's events in time order: milestone starts and ends, tool calls, failed tool
  calls, and each Foreman phase's start (`↓ Phase 1 · Implement`, `↓ Phase 2 · Retrospective`)
  and end (`stop`). A background-task notice shows nothing. It opens on the newest event and follows new ones at the bottom;
  once you scroll up, it holds still until you scroll back down.

It re-reads when you press `r` and every 2 seconds by default. It never writes and never controls
a build. A stream that is missing or cannot be read does not crash a screen: the rollup and the
feed show one explanatory row, and the browser lists that build with no milestones.

## Run

Requires Python 3.11 or later.

```bash
python3.11 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/delta-tui --root /path/to/framework/data      # the browser over every build there
.venv/bin/delta-tui --project /path/to/a/build          # one build's rollup
.venv/bin/delta-tui --project /path/to/a/build --thread <thread-id>   # a specific lifecycle stream
.venv/bin/delta-tui --root /path/to/framework/data --refresh-interval 0   # refresh on `r` only
```

`--root` defaults to `.`, and `--refresh-interval` to `2.0` seconds. A thread id is the name of
a lifecycle stream under the build's `.claude/`, without `.jsonl`; without `--thread`, the newest
stream is read.

Keys: `enter` open a build (browser) · `f` its feed (rollup) · `escape` back (feed, and a rollup
opened from the browser) · `r` refresh · `q` quit.

## Layout

```
delta_tui/__init__.py   # exports the data models and readers
delta_tui/data.py       # read-only readers: the rollup, build discovery, the event feed
delta_tui/app.py        # the Textual app: browser, rollup and feed screens, the refresh model
tests/                  # fixture-backed data tests and headless pilot tests
scaffold/tui/           # the template a build starts from, its test fixtures included
.ai/_directives/        # the directive this release was built from
```

Run the suite with `.venv/bin/pytest`.

## How it is built

The factory builds this project from its directive: the front door
`.ai/_directives/DeltaTui.md`, the contract `DeltaTui.contract.md` (the source of truth) and
`DeltaTui.golden.md` (the milestone structure). The contract's §9 lists every item it reads from
a factory build.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
