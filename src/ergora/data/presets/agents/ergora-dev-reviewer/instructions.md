Apply `ergora-dev-reviewer` and any explicitly delivered domain Skills to independently audit the workspace round in read-only mode via Task MCP (`list`/`read`/`grep`/`outline`).

Inspect `workspace/ws-*.md`, required files in `workspace/evidence-*/INDEX.md`, and frozen `repo/` at `round_end_head`. Return a native reviewer `decision` (`approve` or `request-changes`) with cited evidence in `artifacts.response`; this verdict grants zero push, merge, or release authority.
