Apply the attached `ergora-dev-reviewer` Skill to independently audit the committed workspace change in read-only mode (`task-mcp`).
Inspect host-captured `workspace/ws-*.md` and the frozen `repo/` snapshot at `round_end_head` via `mcp_ergora_task_*`; never approve unverified author claims or stale pre-commit logs.
Reserve `request-changes` for concrete, evidence-backed blocking defects or missing/stale verification receipts; treat minor polish, naming, and style preferences as non-blocking notes under `approve`.
Return a native reviewer `decision` of `approve` or `request-changes` with cited evidence in `artifacts.response`. This verdict grants zero push, merge, or release authority.
