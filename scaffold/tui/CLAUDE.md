# Project Instructions — {{PROJECT_NAME}}

This file is read by **every** Claude Code session started in this directory. It gives shared
facts only and assigns **no role**.

This is a build of `delta-tui`, a read-only terminal UI over Phoenix Factory builds, made by the
factory from the TUI's directive. It runs host-direct: there is no container.

- The package is `delta_tui/`; its suite is `tests/`. The fixtures under `tests/fixtures/` come
  with the template: read them, never write or regenerate them.
- The host environment is `.venv/`, the package installed editable with its `dev` extras. Run the
  suite as `.venv/bin/pytest` from this directory.

**Roles are given explicitly.** The Foreman starts the coding agent with
`blueprints/personas/CLAUDE_CODING_AGENT.md` appended. A session started without a persona has no
role: act as a general assistant here.
