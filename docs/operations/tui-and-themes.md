# Interactive TUI, Console Shortcuts, and Themes

English · [简体中文](../zh-CN/operations/tui-and-themes.md) · [Documentation](../README.md)

Ergora provides a full-screen terminal cockpit (`ergora ui terminal`), monochrome themes (`ergora ui theme`), and an Obsidian Dark web console (`ergora ui web`). All UI assets stay local and offline.

## 1. Install Optional TUI Extras

For rich line editing and keyboard completion, install the optional `tui` extra:

```bash
pip install '.[tui]'
```

Check optional package readiness at any time:

```bash
ergora doctor --json
```

If `prompt_toolkit` is absent, `ergora ui terminal` falls back to standard line input without errors.

## 2. Start and Use the Terminal Cockpit

![Ergora inline TUI session](../assets/demos/tui-inline-session.svg)

Start the console. Enter sends input, Esc+Enter adds a line, and Page Up or Page Down scrolls the transcript. Start with `/status`, `/autopilot`, `/card`, `/session`, `/backend`, or `/help`.

```bash
ergora ui terminal
```

You can also bind a project, attach an Autopilot run, inspect or continue a recorded native agent session, or opt in to foreground native turns:

```bash
ergora ui terminal --project demo-opt --run RUN_ID
ergora ui terminal --project demo-opt -p "/status"
ergora ui terminal --project demo-opt -c
ergora ui terminal --project demo-opt --native-session SESSION_ID --enable-turns
```

Common startup flags:

| Flag | Purpose |
|---|---|
| `--project PROJECT` | Bind the terminal to one registered project |
| `-p, --prompt PROMPT` | Run one initial slash command (or opt-in turn) on startup |
| `-c, --continue` | Attach to the most recently active native session for the project |
| `-r, --resume, --native-session SESSION` | Attach to an explicit recorded native session ID under the project |
| `--supervisor-session ID` | Optional persistent Autopilot session ID to inspect/bind |
| `--run RUN_ID` | Optional Autopilot run ID to attach directly |
| `--agent-role ROLE` | Optional native agent role for starting a new native session |
| `--enable-turns` | Opt in to sending foreground native agent turns for plain prompts |
| `--banner` | Print one ANSI-free banner for non-interactive CI output |
| `--allow-shell` | Allow `!command` local execution without shell expansion |

### Input Prefixes

The TUI composer supports three explicit prefixes plus opt-in plain prompts:

| Prefix | Action | Example |
|---|---|---|
| `/` | Run an explicit slash command | `/status`, `/autopilot`, `/card` |
| `!` | Run a local command directly when you pass `--allow-shell` (`stdin` closed, output bounded) | `!git status -sb` |
| `?` | Show the static terminal keyboard shortcuts | `?` |

Plain piped text in non-TTY mode never triggers an unintended backend send unless `--enable-turns` is explicitly enabled.

### Core Slash Commands

Type a unique slash-command prefix, such as `/stat` for `/status`. Press Enter to run it or Tab to complete it. An ambiguous prefix such as `/st` shows the matching commands.

| Command | Purpose |
|---|---|
| `/status`, `/doctor` | Show project state, native session, bound Autopilot projection, advisory card, and optional extras |
| `/autopilot` | Inspect and control the bound Autopilot run (`status`, `attach`, `detach`, `advance`, `pause`, `checkpoint`, `decide`, `note`, `stop`, `events`) |
| `/card` | Inspect, confirm once, decline locally, or review session-only comparisons for the Phase 1 advisory preparation card |
| `/session` | List, inspect, attach, start, detach, or check `continuation_receipt` for project-bound native sessions |
| `/stop` | Stop an explicit target independently: `/stop turn`, `/stop run [reason]`, or `/stop detach` |
| `/backend`, `/agents`, `/diff` | Preview or apply per-role backends/models (`preview_sha256`), list recorded native runs, or check working-tree git status |
| `/clear`, `/help`, `/exit` | Clear visible transcript, show commands and bound shortcuts, or exit (`/quit`) |

### Separated Identities and Phase 1 Advisory Cards

Native agent sessions (`--native-session` / `/session`) are resolved strictly under the selected project and never flow into supervisor lookup or silent creation. Autopilot runs (`--run` / `/autopilot attach`) are attached independently with cross-project rejection. `/card` projects `engine.project_session_next` into a read-only preparation card that suppresses dispatch on STOP, stale state, missing inputs, or review warnings, and only submits via typed engine APIs on explicit human `/card confirm`.

## 3. Built-in Terminal Keyboard Shortcuts

The terminal cockpit binds these keys directly (inspect anytime with `?` or `/help`):

| Keys | Action |
|---|---|
| `Enter` | Send command or prompt (when idle; `/stop` also accepted while busy) |
| `Esc+Enter` | Insert newline in composer |
| `Tab` | Complete slash command |
| `Ctrl+C` | Clear composer when idle; interrupt active foreground turn, advance, or `!shell` when busy |
| `Ctrl+D` | Exit when idle; interrupt active foreground turn, advance, or `!shell` when busy |
| `PageUp` / `PageDown` | Scroll transcript viewport up / down |
| `?` | Show shortcut summary |

## 4. Obsidian Dark Theme

Ergora uses a restrained **Obsidian Dark** monochrome palette (`#0D0F12` canvas, `#13161B` surface, `#F8FAFC` pure white highlights) paired with the monochrome **Convergent Prism** mark.

Inspect theme tokens:

```bash
ergora ui theme show
ergora ui theme banner
```

## 5. Obsidian Web Console Controls

Start the local web console (requires the `web` extra, installed by default via `scripts/install.sh`):

```bash
ergora ui web
```

You can also use the alias `ergora ui web --port 8977`. The console listens only on loopback (`127.0.0.1`), loads zero external CDNs, and defaults to Obsidian Dark.

Web console controls:

- Press `Ctrl+K` / `Cmd+K` to open the command palette.
- Press `Alt+G` to open the Goal Mode drawer, `Alt+T` to toggle Obsidian Dark and Light theme, and `Alt+R` to refresh workspace state.
- Use the top-right status button to inspect read-only Goal Mode status.

See [console sign-in](console.md) and [diagnostics](../reference/cli.md#diagnose-and-repair).
