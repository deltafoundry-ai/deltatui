# Strategic Directive: DeltaTui

The directive for `deltatui`: a **read-only terminal UI** over Directive Loop builds. It reads
each build's `.claude/` event streams and its retrospective, and shows a browser of the builds under a root, a
per-milestone rollup of one build, and a chronological feed of its events, re-read on `r` and on
a bounded interval poll. It never writes and never controls a build.

The prescription lives in the sidecars, which the synthesis engine derives from this file's path:

- **`DeltaTui.contract.md`** — the source of truth: dataclass shapes, reader semantics, the
  Textual screens, the read-only and refresh invariants, the framework interface (§9) and the
  `@produces` surfaces.
- **`DeltaTui.golden.md`** — the milestone structure: M1 data layer, M2 rollup app, M3 project
  browser, M4 feed screen and auto-refresh.
- **`DeltaTui.architect.md`** — the directive's history. No code reads it.

When a `.golden.md` sidecar is present it wins over any embedded plan, so nothing here drives
synthesis directly.
