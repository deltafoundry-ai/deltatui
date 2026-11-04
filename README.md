# delta-tui

A **read-only terminal UI** for Phoenix Factory builds. It reads each build's `.claude/` event
streams (the Foreman's milestone-lifecycle JSONL and the hook log `claude_code_events.jsonl`) and
shows three screens:

- **Browser:** the builds under a root, most recently active first, with each one's milestone
  count and latest status.
- **Rollup:** one build's milestones: status, duration, tool calls, errors and phases.
- **Feed:** one build's events in time order: milestone starts and ends, tool calls, failed tool
  calls, prompts. It opens on the newest event and follows new ones at the bottom; once
  you scroll up, it holds still until you scroll back down.

It re-reads when you press `r` and every 2 seconds by default. It never writes and never controls
a build.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/delta-tui --root /path/to/framework/data      # the browser over every build there
.venv/bin/delta-tui --project /path/to/a/build          # one build's rollup
.venv/bin/delta-tui --project /path/to/a/build --thread <thread-id>   # a specific lifecycle stream
.venv/bin/delta-tui --refresh-interval 0                # refresh on `r` only
```

`--root` defaults to `.`, and `--refresh-interval` to `2.0` seconds.

Keys: `enter` open a build (browser) · `f` its feed (rollup) · `escape` back (feed) ·
`r` refresh · `q` quit.

## Layout

```
delta_tui/data.py   # read-only readers: the rollup, build discovery, the event feed
delta_tui/app.py    # the Textual app: browser, rollup and feed screens, the refresh model
tests/              # fixture-backed data tests and headless pilot tests
scaffold/tui/       # the template a factory build of this project starts from
```

Run the suite with `.venv/bin/pytest`.

## How it is built

The factory builds this project from its directive: `.ai/_directives/DeltaTui.contract.md` (the
source of truth) and `DeltaTui.golden.md` (the milestone structure). The contract's §9 lists every
item it reads from a factory build.
