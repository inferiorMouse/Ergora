# Configure and authenticate Agents

English · [简体中文](../zh-CN/agents/configuration.md) · [Documentation](../README.md)

## Install and authenticate Agent CLIs

For the [first verified input](../getting-started.md), you can stop after the offline checks. To run the bundled report author, install [Antigravity CLI](backends.md#antigravity-cli) on Linux/WSL2. Make `agy` available on the launching shell’s PATH and complete its native login. For other tasks, check `ergora project role-bindings PROJECT_ID` and the selected definition before choosing a login.

The control-plane installer does not install model CLIs. Default roles invoke `codex` from PATH; selecting Claude Code invokes `claude`. On Linux, you can save the official installer first and then execute it:

```bash
mkdir -p "$HOME/.local/share/ergora-tools/installers"
curl -fsSL https://chatgpt.com/codex/install.sh \
  -o "$HOME/.local/share/ergora-tools/installers/codex.sh"
sh "$HOME/.local/share/ergora-tools/installers/codex.sh"
export PATH="$HOME/.local/bin:$PATH"
codex --version
codex
```

During the first interactive `codex` session, choose account or API authentication. See the [official OpenAI installation instructions](https://learn.chatgpt.com/docs/codex/cli) and [authentication instructions](https://learn.chatgpt.com/docs/auth). Ergora invokes `codex` with its own native configuration and environment; custom API providers follow Codex's own `config.toml` or profile settings. A missing fixed API-key variable does not block a backend that can authenticate itself. Provider requirements still apply, and actual authentication failures remain task failures. Start services with the intended `HOME`/`CODEX_HOME`; Ergora does not log in or copy login state.

Claude Code is optional. Install it according to the [official setup instructions](https://code.claude.com/docs/en/setup):

```bash
mkdir -p "$HOME/.local/share/ergora-tools/installers"
curl -fsSL https://claude.ai/install.sh \
  -o "$HOME/.local/share/ergora-tools/installers/claude-code.sh"
bash "$HOME/.local/share/ergora-tools/installers/claude-code.sh"
export PATH="$HOME/.local/bin:$PATH"
claude --version
claude
```

Complete [Claude authentication](https://code.claude.com/docs/en/authentication) during the first interactive session. The standalone installers above do not require Node.js; if you use npm or another installation method, follow its official dependency requirements. Confirm that the commands are available in the same shell that starts Ergora, then run `ergora doctor --project PROJECT` and execute an explicit small task. Installation/version checks do not establish authentication or acceptance of a model task.

## Bind role backends and models

Configure per-role backends, models, and reasoning effort for a project with `ergora project bind-roles` (preview first with `--dry-run`, then apply with `--revision` and `--preview-sha256`), or through the console's Tool bindings page:

```bash
ergora project role-bindings PROJECT_ID
ergora project bind-roles PROJECT_ID --preset dev-loop --dry-run
```

Writing a project binding reports `authentication: not_checked`; saving configuration proves no login, connectivity, or successful model run. Use the intended `HOME`/`CODEX_HOME` for the processes that launch Ergora. Provider requirements and actual authentication failures remain visible.

## Your first project and tool choices

“New project” at the upper right of the page registers an existing Git repository; GitHub/GitLab is not required. Select each layer separately on the tool bindings page:

|Layer|Available implementations|Actual consumers|
|---|---|---|
|Inventory / planning / implementation / review and training proposal roles|Codex, Claude Code, Antigravity CLI, [pi](backends.md#run-gemini-through-pi) and custom commands. See `compatible_tools` in `ergora project role-bindings PROJECT_ID` for role-specific options.|Standalone calls, workflow graphs, and checkpointed Autopilot runs|
|Memory|SQLite|Save, revise, retrieve and restore|
|Skill candidates|Manual import|Trusted evaluation and explicit adoption|
|Source material|Explicit URL|Bounded observation, snapshots and review|
|Project issues|Local manual, GitHub, GitLab|Local manual tracking; same-repository PR/MR review collection (`ergora review collect` for GitHub and GitLab); bounded read-only GitHub inspection (`ergora ops github`)|

Authenticate using each tool's login or environment variables. Configuration stores only credential variable names; do not enter secrets on the page. Select the model for each role separately. pi requires a `provider/model` ID. Implementation and review default to Codex. Custom commands receive prompts on stdin and start through argv, without shell concatenation. Installed, connected, authenticated and accepted through a task are distinct states.

## Effective bindings and run snapshots

`ergora project show --effective PROJECT_ID` and `GET /api/projects/PROJECT_ID/configuration` return the same read-only result. `ergora project show PROJECT_ID` returns both `raw` and `effective`. Use `--raw` for the saved document alone. Both views redact proxy credentials. A lightweight project's effective view uses `schema_version: 1`, `resolution_version: 1` and `scope: project-bindings`. A unified registered project uses `scope: registered-project` and includes the normalized definition, digest and publication status in `registration`, covering templates, execution directories and checks/policies. Template inputs, tool-internal defaults, authentication and service connections remain owned by their respective entry points. See [project definitions](../projects/registration.md) for unified registration, publication checks and resuming the original registration intent.

`project` contains ID, Git root and current revision. Each `layers` entry has `binding`, `source` and `validation`. Source `project` identifies a saved field. `inherited` means a project missing a role inherits `bindings.implementer`. `default` means a missing support layer uses a fixed default: memory=sqlite, research=urls, other support layers=manual. New projects still save the complete recommended bindings in effect at creation.

`sha256` is computed after removing itself, using UTF-8 JSON with sorted keys, compact separators, preserved Unicode and nonfinite numbers refused. It identifies this view's content and cannot replace evidence digests for Development Tasks, artifacts or trusted checks. View validation invokes no tools. Invalid inheritance reports the exact layer error; explicitly save a compatible binding. Check authentication and availability separately through doctor.

A standalone Agent call saves this view as `configuration` in its run record before starting the tool, retaining original `binding/project_revision`. Checkpointed Autopilot runs and frozen workflow manifests likewise snapshot effective bindings at start/freeze time. Later project or recommended-default changes do not update in-flight runs; old run records are never rewritten. Actual Skill/memory context is recorded separately in invocation records. This snapshot does not claim to freeze all external tools' internal behavior.

Continue: [Register a project](../projects/registration.md) · [Select and invoke Agent backends](backends.md).
