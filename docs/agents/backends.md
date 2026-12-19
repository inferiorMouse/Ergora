# Select and invoke Agent backends

English · [简体中文](../zh-CN/agents/backends.md) · [Documentation](../README.md)

Inspect the project role matrix with `ergora project role-bindings PROJECT`. Select a supported backend for the leaf and inspect its configuration with `ergora doctor --project PROJECT`. Authentication and an actual successful Agent Run require separate evidence. [Agent configuration](configuration.md)

## Project selection and standalone calls

Select a tool for each role in “Tool bindings”, or use JSON. Use the top Role Backend and Model Routing Matrix to switch multiple roles by template or edit per-role bindings directly. `POST /api/projects/{project_id}/role-bindings/preview` computes `preview_sha256` without writing files. Console batch apply sends `preview_sha256` with the expected project `revision`. `PUT /api/projects/{project_id}/role-bindings` requires both values. Ergora checks them before writing. Backends with a `model` schema field accept custom model IDs alongside `model_catalog` suggestions. Batch updates keep frozen running tasks unchanged and never switch models silently:

```json
{"tool":"codex","model":"YOUR_MODEL_ID"}
```

```bash
ergora project show my-project --raw
ergora project bind my-project planner --binding planner.json --revision CURRENT_REVISION
ergora workflow plumbing agent run my-project planner --prompt plan-request.md --template repository-governance
ergora workflow plumbing agent runs my-project
ergora workflow plumbing agent output my-project RUN_ID
```

![Terminal demonstration of multi-provider role and model routing preview and atomic apply](../assets/demos/role-model-routing.svg)

`--template` requires the role's actual structured artifacts; omitting it retains ordinary text invocation. Neither grants formal acceptance. Codex uses the role's default CLI sandbox. If the system cannot provide that sandbox, explicitly set `"sandbox":"current-container"` only after accepting the current container/user boundary. There is no automatic downgrade. Claude Code owns its authentication; its review/proposal roles use Read/Grep/Glob with session persistence and extra MCP configuration disabled. Codex remains the default reviewer.

### Set reasoning effort for each Agent

Add `reasoning_effort` to a Codex binding or `effort` to a Claude Code, Antigravity CLI or pi binding. For example, use one of these bindings.

```json
{"tool":"codex","model":"YOUR_MODEL_ID","reasoning_effort":"high"}
```

```json
{"tool":"claude-code","model":"YOUR_MODEL_ID","effort":"medium"}
```

Set project roles in “Tool bindings” or `project bind`; set specialist instances in their `agent.json.backend` or the Development Task's `composition.backend_overrides[<instance_path>].binding`. Development Tasks freeze the complete configuration. Changing project bindings or publishing an Agent version does not rewrite existing tasks. Parallel review branches can select separate backends, models and effort, following the original DAG and ancestor concurrency quotas.

Codex fixed levels are `low/medium/high/xhigh/max/ultra`. Select `persistent` explicitly on a Codex leaf using `gpt-6.3-astra`. A reviewer cannot inherit this mode from a writer or a shared configuration. Saving a native session is a separate choice.

An explicit binding overrides model and effort defaults. When a TOML file selects `profile = "work"`, Ergora resolves `[profiles.work]` before checking the provider, model and effort. Native calls pass the selected inference settings directly so the CLI can skip the inline profile selector. Restricted calls ignore ambient defaults. For custom routing, pass `--codex-config` with the selected provider table and use environment variable names for credentials.

Antigravity CLI 1.5.22 and Claude Code 2.1.312 list `low/medium/high/xhigh/max` in help. Both backends project `effort` to native `--effort`. Claude Code 2.1.312 also accepts `ultracode`, a workflow mode with model and account prerequisites. Omitting the field leaves effort selection to the native CLI. Claude organization policies can cap effective effort. In JSON mode, cap warnings may appear only in native debug logs.

See [official Codex configuration](https://developers.openai.com/codex/config-reference/), [Claude CLI flags](https://code.claude.com/docs/en/cli-reference#cli-flags) and [Claude model configuration](https://code.claude.com/docs/en/model-config). Binding validation refuses unsupported fields. Whether an accepted field works at the model still needs an actual invocation.

### Run Gemini through pi

Install [pi](https://pi.dev/) on the service PATH and configure the provider with `/login` in pi or its environment credentials. Ergora invokes `pi` directly. The binding requires a `provider/model` ID and accepts custom models.

```json
{"tool":"pi","model":"google-ai-ultra/gemini-4-neon","effort":"xhigh"}
```

With `project bind-roles --set`, `reviewer=pi:provider/org/model:free:high` selects `provider/org/model:free` at `high`. Use a JSON binding to disambiguate a model ID that ends with an effort name.

To switch a prepared reviewer from Antigravity, check the route before calling `run-input` with the same options.

```sh
ergora workflow plumbing check-input demo ./review-input --mode task-mcp \
  --backend pi --model google-ai-ultra/gemini-4-neon --effort xhigh \
  --allow-provider-switch --backend-reason "Use the configured pi provider"
```

The reviewer’s original minimum still applies. An `xhigh` floor excludes `high`. Ergora passes optional `effort` as `--thinking` and checks the provider, model and requested level on completed assistant turns. Some models limit the supported levels. A silent change by pi fails validation.

For each call, Ergora stages only the available `auth.json` and `models.json` from `PI_CODING_AGENT_DIR` (default `~/.pi/agent`) in a private temporary directory and removes it after the call. pi's automatic context, Skill and extension discovery are disabled. The system prompt carries the result schema so the user message stays unchanged.

`text-only` and `task-mcp` run in an empty working directory. Only `task-mcp` exposes the frozen tools. Ergora limits their responses to 20 KiB for pi 1.10.0 and verifies the read content delivered to the model. In `native`, implementers use pi’s workspace tools and read-only roles receive `read,grep,find,ls` with MCP disabled. pi records the workspace path in native session events. Use a neutral checkout path for shareable evidence. pi does not support `workspace-task-mcp`.

### Current configuration evidence and pending capabilities

The frozen binding records the requested effort. The native arguments record what Ergora sent, using `-c model_reasoning_effort=...` for Codex, `--effort` for Claude and Antigravity, and `--thinking` for pi. Applied effort remains unknown unless reported by the native CLI or service. Process success and structured output establish completion and result shape.

Codex retains the original result schema for local validation. For a local bounded-array reference with only a `minItems` sibling, the backend can expand the complete array definition and conjoin its lower bounds in a separate native schema. Item, upper-bound, uniqueness and object constraints remain intact. Unsafe expansion fails before starting the CLI with the schema location and reason; unrelated schemas keep their existing behavior. This conversion does not establish provider support for every remaining keyword or model, and a provider rejection does not trigger a retry or a weaker schema.

Only explicit binding values and existing defaults are implemented. Unified fixed/preset/planner/automatic selection and its configuration/freeze contract remain future work. Existing workflow presets and native CLI profiles do not implement tuning presets or automatic selection. Model/effort fallback and larger budgets require their own explicit policy; do not silently change them. Claude text-only adds `--safe-mode`; the documented native behavior disables workflows, so an `ultracode` request does not establish an active ultracode workflow. Native precedence/caps and actual application remain separate. See the [backend guide](#set-reasoning-effort-for-each-agent).

DeepSeek's current `context_window`/`max_tokens` populate SDK model-registry capacity descriptions; this is not a verified per-request hard token cap. Retain the original per-call wall-time, reported-cost and continuation semantics rather than treating different native controls as a common budget guarantee.

Inspect the supported roles and modes for the selected backend before dispatch. Keep the original project revision with the run.

### Review a repository using Ergora

Register this or another repository as a review project and select an available reviewer backend different from the actual author's. For example, write `reviewer.json` as `{"tool":"claude-code"}`, then run:

```bash
ergora project add self-review --repo /PATH/TO/REPOSITORY
ergora project show self-review --raw
ergora project bind self-review reviewer --binding reviewer.json --revision CURRENT_REVISION
ergora workflow plumbing agent run self-review reviewer --prompt review-request.md --template repository-governance --timeout 900
ergora workflow plumbing agent runs self-review
ergora workflow plumbing agent output self-review RUN_ID
```

In `review-request.md`, give original requirements and the exact candidate SHA. For uncommitted work, separately list complete changes, new files and digests. Supply actual validation commands/results and unverified scope, and specify read-only inspection boundaries. If specialist instructions are needed, obtain them with `show --material` in the [definition library](../definitions/agents.md) and explicitly include them. Definitions/inherited resources are not loaded automatically here. Backends retain their own login/environment; do not include keys in the request.

Allow read methods the selected backend actually has. Codex typically inspects source with read-only shell commands; Claude can use Read/Grep/Glob. Do not forbid all commands while listing only another backend's proprietary tools. Alternatively attach complete new-file contents and check input digests. Recheck material readability after changing backend. A request-changes result caused by inability to inspect is not a confirmed source defect.

This template requires `review-report`, `handoff` and explicit `approve/request-changes`. Inspect original structured results/digests in run records and resolve each finding. Process success, structural validity and review approval need separate checks. Failure/timeout is not a pass. Retain reasons for same-backend fallback. A standalone independent call produces no formal workflow approval or trusted acceptance.

### Custom commands

An ordinary `{"tool":"command","argv":["/path/to/program"]}` continues receiving plain stdin text. Formal stages or `--template` calls require:

```json
{
  "tool": "command",
  "argv": ["/path/to/agent-wrapper"],
  "protocol": "stage-json",
  "capabilities": ["repository-read", "plan-write"]
}
```

stdin is `{schema_version, role, prompt, result_schema}`. stdout must contain only one JSON object matching result_schema; write diagnostics to stderr. The schema requires summary and required artifacts, plus explicit approve / request-changes for review. Declared capabilities must cover the role's requirements. They declare compatibility, without proving tool quality or isolation. Execute commands through argv; templates embed no commands.

### mini-swe-agent

```bash
bash scripts/install-agent.sh mini-swe-agent
```

Pinned source and its independent venv default to `~/.local/share/ergora-tools/mini-swe-agent/`. Put that Python's absolute path in the implementation-role binding:

```json
{
  "tool": "mini-swe-agent",
  "python": "/YOUR_HOME/.local/share/ergora-tools/mini-swe-agent/.venv/bin/python",
  "model": "YOUR_PROVIDER/YOUR_MODEL",
  "step_limit": 30,
  "cost_limit": 3.0
}
```

The provider's environment variables supply authentication. mini supports implementation, without serving as a read-only independent reviewer. Its driver uses native LiteLLM tool-call models and consistent Bash tool instructions, retaining the trajectory. On completion it writes final text to the submission file in the run archive, then uses the prompted command to submit the body to the same structural validation. Empty submission fails. Shell actions remain in the outer monitor's process group under the overall task timeout; one action can consume all remaining time. Costs use upstream reports. One API request may exceed the remaining budget; this is not a prepaid-spend ceiling. Installation and CPU SDK checks do not establish model quality.

### Antigravity CLI and DeepSeek CLI

On Linux/WSL2, install and configure [Antigravity CLI](https://antigravity.google/docs/cli/headless) or [DeepSeek Harness CLI](https://github.com/deepseek-ai/deepseek-harness/tree/master/apps/cli). Bind the implementer to `{"tool":"antigravity-cli"}` or `{"tool":"deepseek-cli"}`. Set `executable` to an absolute path if `agy` or `dsh` is outside the service's PATH.

```bash
ergora project bind PROJECT implementer --binding implementer.json --revision CURRENT_REVISION
ergora doctor --project PROJECT --probe --timeout 5
ergora workflow plumbing agent run PROJECT implementer --prompt task.md --timeout 300
```

Antigravity uses its native login. Its binding can set optional `model` and `effort`. For native implementer calls, Ergora requests the terminal sandbox with `--sandbox`. Its effect depends on Linux namespace support and native permissions. Headless Antigravity can deny a tool request that needs approval and still return a successful answer. Check the actual Git diff and test results to confirm implementation. [Antigravity headless permissions](https://antigravity.google/docs/cli/headless) · [Sandbox requirements](https://antigravity.google/docs/sandbox/)

For standalone calls, `text-only` installs an isolated `PreToolUse` deny hook and session-only tool deny rules, while `task-mcp` exposes only Ergora's frozen read-only `ergora_task` tools inside a Linux Landlock filesystem boundary. The adapter pins the executable, runs in an empty isolated working directory with a per-call `HOME`, temporary directory, and read-only authentication copy, and audits native tool events. Landlock leaves host networking unisolated, and the CLI still contacts its inference provider. [Fixed attachments through task MCP](../definitions/workflows/leaf-calls.md#read-fixed-attachments-through-task-mcp)

Antigravity CLI 1.5.22 truncates wrapped user text at 192,000 UTF-8 bytes. Ergora limits the compiled prompt to 190,000 bytes in `text-only` and `task-mcp`. It reports the actual size when the prompt exceeds the limit. Shorten optional context, spill large materials through `task-mcp` attachments or a frozen repository view, or explicitly select another approved backend. Because Antigravity CLI also truncates MCP tool outputs above 10 KiB (10,240 bytes) into unreadable scratch files, Ergora pins `max_response_bytes` to 9,216 serialized bytes on `antigravity-cli` `task-mcp` scopes and cross-checks intact native read output digests during receipt verification.

DeepSeek uses the configured default model and the headless profile with the native `workspace-write` preset. Ergora supplies the task on stdin and uses a final CLI overlay to select a fresh session and JSON output. The shipped DeepSeek Harness CLI 0.2.2-rc.2 headless profile resolves API keys from the launch environment, the working directory's `.env`, then `DSH_HOME/.env`. Using GUI-managed keys or sign-ins requires explicitly enabling their providers in native configuration. [DeepSeek headless credentials](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.2.2-rc.2/packages/bundle/headless/README.md#credentials)

Both adapters run one native implementer request in a trusted workspace. Use a separate worktree for each concurrent implementation task. Ergora checks the working directory, native identity and successful completion, then validates the stage schema when present. The run retains raw stdout and stderr. `ergora doctor --project PROJECT --probe` can check the executable version and reports authentication as `not_checked`. The [DeepSeek Harness SDK adapter](deepseek-harness.md) remains available for restricted leaves.

## Maintain built-in component descriptions

`src/ergora/data/components.json` supplies built-in roles/tool descriptions at catalog `schema_version: 1`. Roles save capability requirements, display information and recommended bindings for new projects. Components save implemented driver names, capabilities, operations, platforms, probe methods, configuration fields and installation sources. `ergora tools list` and Web bootstrap return these descriptions; binding forms are generated from their fields. ForgeKernel/mini installers also read pinned sources/commits from this file.

To reuse the existing `command` driver, add a packaged component with `implementation: "command"`, matching `tool.const` and existing configuration fields. Templates/pages need no vendor-specific branch. Rebuild/install to apply the change. The same implementation still checks ordinary commands, `stage-json`, role capabilities and trusted acceptance. Actual drivers, cleanup and new operation semantics require code adaptation/contract acceptance; adding a description does not support a new SDK automatically.

Forms currently support string, number, integer, array and enum. `x-ergora-*` fields supply only form enum labels, platform defaults, project task-queue defaults and input steps. Descriptions are not injected into saved bindings/run snapshots and do not change Agent runtime defaults. Core structural validation uses the same configuration JSON Schema; business owners retain role, path, URL and trusted-gate checks. See [contracts and identities](../architecture/contracts/formats.md) for types, error paths and compatibility. The catalog loads no user Python plugins or key values.

The `model_catalog` in `ergora project role-bindings PROJECT_ID` lists supported invocation modes, including `text-only` and `task-mcp` for pi. Task MCP reads only the selected leaf's and ancestors' fixed resources, mounted external artifacts, and any frozen repository view. Claude uses bare-mode authentication, while Antigravity confines the subprocess with Linux Landlock. [Fixed attachments through task MCP](../definitions/workflows/leaf-calls.md#read-fixed-attachments-through-task-mcp)

Before independent composition calls, use `workflow plumbing check-input` to inspect [capabilities and permission chains](../definitions/workflows/leaf-calls.md#inspect-capabilities-and-permissions-before-invocation). The report combines current backend contracts with original admission. The actual call repeats admission and saves a policy with the same structure. A new restricted backend must implement `composition_policy` for its mode.

## Writable calls for specialist work instances

Formal `work-units` maps each original unit to a frozen implementer instance; see [specialist executors and original work units](../definitions/workflows/contracts.md) for configuration/support. workspace-task-mcp reuses the same backend Interface, fixed resource service, native process supervision and call records. Codex explicitly enables workspace shell/file tools while disabling ambient rules, Skills, plugins, hooks, web and implicit sub-Agents. Reasoning configuration still consumes only whitelisted fields. Policy separately records native tool configuration and the absence of OS/network isolation; permission instructions are not enforced isolation.

Invocation evidence includes original formal-call, complete input snapshot/prompt, actual argv/cwd/stdin SHA, native MCP receipts, structured result and final original work receipt. The trusted Executor owns commits/deterministic checks. This workspace mode currently supports only explicitly selected current-container Codex/Linux/WSL2. Claude retains supported read-only review modes; unverified new writable compositions are refused. Changing mode on an old independent read-only entry cannot grant write authority.

## Implementation and review

Bind `{"tool":"codex","model":"MODEL_ID"}` or `{"tool":"claude-code","model":"MODEL_ID"}`. Omit the model field to use the tool's own configuration; authentication uses the tool's environment / login. For a custom tool, use `{"tool":"command","argv":["/path/to/tool","arg"]}`: the prompt is stdin, the working directory is the registered project root, and no shell concatenation is used. Relative executable paths resolve against the project root.

`ergora workflow plumbing agent run` starts an independent process each time. Codex uses ephemeral sessions, and reviewers **default** to a read-only sandbox; saved bindings can explicitly override this with another supported sandbox. On Linux, `current-container` uses the current trusted container and user permissions. Before invocation, use `ergora project show --effective PROJECT` to check the reviewer's effective binding and its source; invocation records also preserve that binding and a configuration snapshot. Claude reviewers restrict built-in read tools and use a strictly empty MCP configuration. These restrictions still depend on tool implementation and the actual user / container environment; they do not prove operating-system isolation. The new entry point does not automatically remove the sandbox to make execution succeed.

Ordinary `ergora workflow plumbing agent run` invokes tools in the registered project directory without the formal workflow's outer checkout / before-and-after HEAD monitoring. The formal six stages additionally check that read-only stages did not modify the candidate workspace and verify candidate and independent review evidence. Assess independent processes, backend read-only settings, formal candidate gates, and operating-system isolation separately; none proves the others.

Exit codes, timeouts, and SIGINT cancellation are retained; same-process-group descendants are cleaned up when the command ends. Tools must run as controlled foreground commands. A running record left after machine failure is not a reliable recovery terminal state and requires operator reconciliation; formal workflow recovery uses the reference Temporal implementation. A succeeded return proves only a successful command exit, not formal code review approval.

Continue: [Configure and authenticate Agents](configuration.md) · [Invoke and inspect one frozen workflow leaf](../definitions/workflows/leaf-calls.md).
