# Interactive TUI, Console Shortcuts, and Themes

English · [简体中文](../zh-CN/operations/tui-and-themes.md) · [Documentation](../README.md)

Ergora provides a full-screen terminal console (`ergora ui terminal`), customizable keyboard shortcuts (`ergora ui keymap`), monochrome themes (`ergora ui theme`), and an Obsidian Dark web console (`ergora ui web`). All UI assets stay local and offline.

## 1. Install Optional TUI Extras

The core CLI runs with only `PyYAML` and `jsonschema`. For rich line editing and keyboard completion, install the optional `tui` extra:

```bash
pip install '.[tui]'
```

Check optional package readiness at any time:

```bash
ergora doctor --json
```

If `prompt_toolkit` is absent, `ergora ui terminal` falls back to standard line input without errors.

## 2. Start and Use the Terminal Console

![Ergora inline TUI session](../assets/demos/tui-inline-session.svg)

Start the console. Enter sends input, Esc+Enter adds a line, and Page Up or Page Down scrolls the transcript. Start with `/status`, `/backend`, or `/help`.

```bash
ergora ui terminal
```

You can also bind a project, pick a mode, pass a startup prompt, or resume a previous session:

```bash
ergora ui terminal --project demo-opt --mode guided
ergora ui terminal -p "/status"
ergora ui terminal -c
ergora ui terminal -r SESSION_ID
```

Common startup flags:

| Flag | Purpose |
|---|---|
| `--project PROJECT` | Bind the session to one registered project |
| `-p, --prompt PROMPT` | Run one initial prompt or slash command on startup |
| `-c, --continue` | Continue the latest recorded session for the project |
| `-r, --resume SESSION` | Attach to one recorded session ID |
| `--mode {plan,guided,goal_lock}` | Set the initial execution mode |
| `--model MODEL` | Set the preferred model label for this session |
| `--goal GOAL` | Draft a local Goal Lock contract on startup (`--yes` approves immediately) |
| `--banner` | Print one ANSI-free banner for non-interactive CI output |
| `--allow-shell` | Allow `!command` local execution without shell expansion |

### Input Prefixes

The TUI composer supports five fast prefixes:

| Prefix | Action | Example |
|---|---|---|
| `/` | Run a slash command | `/status`, `/plan`, `/keymap` |
| `@` | Pin a workspace file or path reference into session context | `@train.py` |
| `#` | Pin a persistent session constraint preserved across `/compact` | `#keep baseline unchanged` |
| `!` | Run a local command directly when you pass `--allow-shell` (`stdin` closed, output bounded) | `!git status -sb` |
| `?` | Show the keyboard shortcut cheat sheet | `?` |

### Core Slash Commands

Type a unique slash-command prefix, such as `/stat` for `/status`. Press Enter to run it or Tab to complete it. An ambiguous prefix such as `/st` shows the matching commands.

| Command | Purpose |
|---|---|
| `/status`, `/doctor`, `/config` | Show project state, optional extras, theme, and active settings |
| `/autopilot` | Converse with the persistent Autopilot Template Supervisor (`profiles`, `use profile`, `start`, `status`, `pause`, `auto`, `approve`, `revise`, `stop`) |
| `/plan`, `/permissions`, `/backend`, `/model` | Switch to readonly Plan mode, check boundaries, preview or apply role backends and models (`preview_sha256`), or inspect bindings and set session model |
| `/goal`, `/approve`, `/stop` | Draft, confirm, pause, resume, or stop a Goal Lock persisted to the Autopilot Supervisor session |
| `/dag`, `/agents`, `/review`, `/evidence`, `/diff` | Inspect registered projects, agent runs, review commands and Goal Lock status, evidence, and working-tree diff |
| `/context`, `/compact`, `/rewind`, `/clear` | Inspect pinned context, compact history, rewind checkpoints, or clear transcript |
| `/theme`, `/keymap`, `/console`, `/help`, `/exit` | Manage themes, shortcuts, web console URL, help, and exit |

### Persisted Goal Lock Boundary

`/goal` and `--goal` persist the active Goal Lock contract and revision digest into the TUI's Autopilot Supervisor session under `$ERGORA_HOME/autopilot/sessions/`, so restarting with `ergora ui terminal --resume SESSION_ID` reloads the locked contract and `/exit` guard automatically. Use `/autopilot` (or `ergora workflow autopilot`) to drive config-based workflows under read-only leaf admission; `/goal` does not silently widen readonly grants or authorize real GPU training. See [Autopilot and Supervisor](autopilot.md).

## 3. Customize Keyboard Shortcuts

Ergora ships 15 default keyboard bindings aligned with modern terminal and editor workflows. Ergora stores shortcuts in `$ERGORA_HOME/keybindings.json`.

Inspect active bindings:

```bash
ergora ui keymap
ergora ui keymap --json
```

Override one binding or reset defaults:

```bash
ergora ui keymap --set command.palette=Ctrl+Shift+P
ergora ui keymap --reset
```

Key default shortcuts across TUI and Web Console:

| Action | Default Keys | Scope |
|---|---|---|
| Cycle execution mode (`Plan -> Guided -> Goal Lock`) | `Shift+Tab` | Global |
| Queue a follow-up prompt while running | `Tab` | Composer |
| Open fuzzy command palette | `Ctrl+P` / `Ctrl+K` | Global |
| Interrupt active turn or close overlay | `Esc` | Global |
| Open checkpoint rewind menu | `Esc Esc` | Global |
| Expand full transcript or clear viewport | `Ctrl+O` / `Ctrl+L` | Global |
| Reverse-search history or open `$EDITOR` | `Ctrl+R` / `Ctrl+G` | Composer |
| Switch workspace views (Tasks, Agents, Review, Evidence) | `Ctrl+1` .. `Ctrl+4` | Workspace |
| Open shortcut cheat sheet | `?` | Composer |

If `$ERGORA_HOME/keybindings.json` becomes corrupt, Ergora reports an explicit parse error instead of silently hiding it. Run `ergora ui keymap --reset` to restore clean defaults.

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

Read [Use the local console](console.md) and [Diagnose and manage services](services.md) for loopback authentication and service lifecycle rules.
