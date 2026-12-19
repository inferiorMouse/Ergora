# Invoke and inspect one frozen workflow leaf

English · [简体中文](../../zh-CN/definitions/workflows/leaf-calls.md) · [Documentation](../../README.md)

## Prepare complete single-leaf input

Use an exact instance path to prepare an independently verifiable input bundle. First complete the [kernel-delivery dependency imports](compose.md#run-the-example). Run these commands from the source checkout containing [the illustrative grant](../../../examples/composition/preview-grant.json), or replace that grant path with your own explicitly reviewed file. Create your UTF-8 task file `review-task.txt`, then run:

```bash
ergora workflow plumbing prepare kernel-delivery 1.0.0 root/review/structure/review --grant examples/composition/preview-grant.json --task review-task.txt --directory ./prepared-review --max-prompt-bytes 30000
ergora workflow plumbing verify-input ./prepared-review
ergora workflow plumbing verify-input ./prepared-review --material
```

Preparation still checks current Agent admission. It neither calls models, executes predecessors/ports nor approves workflows. Operators explicitly supply the task; to send execution results to a reviewer, for example, supply the corresponding task materials yourself rather than treating this bundle as verified automatic data flow.

Input contains `request.json`, complete `composition.json`, original `task.txt`, complete `prompt.txt` and every exactly referenced package in `assets/`. Skill-directory scripts/attachments are saved together; complete resource bodies still load root→leaf. `verify-input --material` recompiles the bundled static composition and checks the complete user prompt. It remains usable after source State deletion, without depending on the current backend catalog. Verification executes neither Skills nor backends.

`max-prompt-bytes` must be 1–1,000,000, counting UTF-8 bytes of the complete user prompt; excess is refused without truncation. This does not establish model-token capacity or room for additional backend system prompts. The complete input bundle allows at most 10MB/500 files, 1000 directories and 48 levels, checked during copying too; failure publishes no partial bundle. Save only to a new directory outside immutable definition libraries. Atomic no-overwrite publication supports Linux (requiring renameat2) and Windows, failing explicitly when unsupported. Whole-tree consistency is checked before/after verification; keep input directories stable, as this does not isolate processes belonging to the same user. The input digest covers task, composition, prompt and every asset; it establishes content consistency without authenticating authors or granting execution. Definition-package limits on cross-platform executable bits and same-platform byte preservation also apply.

Input metadata uses [composition-input v1](../../../src/ergora/data/schemas/composition-input.json), retaining referenced Agent v1 and Workflow v1 formats inside the bundle. Actual calls pass admission again through the separate entry below.

## Call a prepared leaf

First [register the project](../../projects/registration.md) and install/authenticate the selected [Agent CLI](../../agents/configuration.md#install-and-authenticate-agent-clis). `prepared-review` is the complete input bundle prepared above:

```bash
ergora workflow plumbing run-input my-project ./prepared-review
ergora workflow plumbing run-input my-project ./prepared-review --backend codex --backend-reason "Selected Codex for this call" --codex-config /PATH/TO/codex.toml --inactivity-timeout 900
ergora workflow plumbing run-input my-project ./prepared-review --backend claude-code
ergora workflow plumbing agent runs my-project
ergora workflow plumbing agent output my-project RUN_ID
```

The exact leaf definition supplies the default backend; `--backend` and `--model` override this call only. Choose a model again when switching backends rather than retaining another backend's model name. Prefer different execution/review backends; when Claude is unavailable, explicitly select Codex/ChatGPT and record why with `--backend-reason`. Failure does not silently retry another backend. Exit 0 means success, 1 means model failure, timeout, startup configuration or structural error, and 2 means input-bundle or mode-admission error.

An independent leaf has an absolute 86,400-second ceiling even when you omit `--timeout`. Fixed effort defaults to a separate 1,200-second inactivity window when both timeout flags are omitted. On a Codex leaf bound to `gpt-6.3-astra`, `--effort persistent` uses the effective wall deadline as the idle limit unless you set an explicit inactivity cap. Saving a native session is a separate choice. After launch, new stdout or stderr and fresh progress or heartbeat events from supported SDKs restart the window. Set `--inactivity-timeout` to change it. An explicit `--timeout` counts wall time from before admission and preparation. With both flags set, the first limit reached ends the call. Each setting accepts 1–86,400 seconds. An inactivity timeout records `timeout_reason: "inactivity"` in the original run.

Alternatively, configure the [DeepSeek Harness read-only backend](../../agents/deepseek-harness.md#deepseek-harness-read-only-leaf-backend) in the exact leaf definition, retaining the full interpreter, model, API service and credential-variable reference; avoid an incomplete `--backend` override. It supports `text-only` and `task-mcp`. Native workspace execution, formal-task recovery and persistent sessions remain unsupported for this backend. Persistent project sessions follow the [supported Codex session contract](../../agents/deepseek-harness.md#project-native-development-sessions).

Omit `--mode` to prefer `task-mcp` when the host, SDK and selected backend support it. Admission reports why it falls back to `text-only`. Required frozen resources and explicit modes must pass admission. Standalone graphs and blind proposers stay `text-only`.

In `text-only` mode, complete ancestor instructions, context, Skill `SKILL.md` bodies and the original task enter the model. Skill attachments remain in the snapshot, but this mode has no file/command/Web/MCP tools and cannot read other materials by path or edit the project. Include candidate code and required evidence in the task body for review. Leaves requesting write, shell or tool-network permissions are refused before invocation; the example implementation leaf, for instance, cannot run through this mode. Native structured-response or interactive tools may remain.

Text-only runs use a new empty cwd, native CLI rule/tool-disabling options and independent sessions. These constrain model tools without providing OS/network isolation; they do not isolate user processes or model-service communication itself. Backends lacking required options fail explicitly. Codex restricted calls always pass `--ignore-user-config`, so custom `model_provider` environments must pass explicit inference routing through `--codex-config`: only model, provider, reasoning effort, `model_context_window`, service tier, and provider transport fields (including `base_url`, `wire_api`, `supports_websockets`, and credential environment-variable references) are consumed. Tool, MCP, Skill, approval and sandbox settings there do not override this mode. Omit the file when using native Codex login; Claude uses native authentication or corresponding environment variables. Do not put credentials in definitions or task bodies.

Each run saves a completely verified input copy, complete prompt, actual argv, stdout/stderr and structured results under State's `runs/`, reusing existing Agent run lists/output and complete backups. Records bind input digest, project revision, requested/actual binding and override reasons. Run lists include only resource identities/provenance; inspect complete bodies as needed against the returned `input_path` with `ergora workflow plumbing verify-input --material`. Read the returned `result` file for `summary` and `artifacts.response`; reviewers additionally provide `approve/request-changes`. Process success and review approval are evaluated separately.

Operators supply single-leaf tasks; graph predecessors and ports do not execute. The original input remains `execution_authorized: false`, and this call creates no formal candidate/approval. Formal serial/parallel scheduling, candidates and approvals use the [formal review](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/definitions/workflows/contracts.md#data-ports-for-formal-read-only-review) and [work-unit](https://github.com/inferiorMouse/Ergora/blob/1dc652ec/docs/definitions/workflows/contracts.md#specialist-writers-and-original-work-units) contracts.

## Read an original composition run by exact ID

`ergora workflow plumbing agent runs` lists only the latest 100 records; `ergora workflow plumbing agent output` provides bounded stdout/stderr. To obtain an original composition run's complete input and structured result, use its exact ID:

```bash
ergora workflow plumbing graph leaf my-project RUN_ID > ./original-run.json
ergora --home /path/to/control-directory workflow plumbing graph leaf my-project RUN_ID \
  --max-result-bytes 16777216 > ./original-run.json
```

This reads the original record by project/ID and the complete input, invocation prompt and result in its original `runs/` slot under the current control directory. It requires no source repository, backend program, authentication or network. After copying the complete control directory, historical metadata's absolute paths remain unchanged, while reading uses the original slot under the new directory. Do not copy only the database and discard run files. Ordinary old `ergora workflow plumbing agent run` still uses `ergora workflow plumbing agent output`; this complete reader targets original composition runs such as `ergora workflow plumbing run-input`.

Returned `run` preserves original status and actual backend/reason. `input.available` verifies complete input against its original digest/request/prompt identity; `prompt.available` independently verifies the original invocation prompt's SHA/byte count against its record. When input is also verifiable, the frozen prompt is compared byte for byte and `prompt.input_compared: true` is set. Unverifiable input leaves this false without preventing preservation of invocation-prompt identity that still matches its record. `result.available` verifies the complete original result SHA and reads its JSON, placing the body in `result.document` without truncating it to a stdout preview. Default result capacity is 8,388,608B; excess explicitly reports unverifiable and can be reread with a larger positive integer capacity. Original saved content remains unchanged.

For a collected text-only graph leaf on Linux/WSL2, `process_start` can report the historical direct child's PID, start ticks and boot ID. The reader checks the receipt against the original run, project revision, instance, frozen preview, saved input and invocation prompt. Check `process_start.state` for unavailable evidence. The process identity describes the original launch.

Each missing item, identity mismatch or excess gets its corresponding `error`; other verifiable materials and the original run status remain visible. Successful observation reads return 0; scripts must inspect each `available` and `run.status`, rather than treating exit 0 as completed review. This reader neither reruns current backend/schema admission nor upgrades historical results to formal approval; downstream reports interpret advice through the trusted reviewer contract.

Original invocation prompts come from shared backend storage at `protocol/prompt.txt`. Actual transport may use stdin or backend request files, so this observation cannot certify stdin delivery for every backend. Read original native history through the [backend guide](../../agents/backends.md). Preserve and reconcile failures/unknowns first rather than automatically resending model calls.

## Inspect capabilities and permissions before invocation

Before actually invoking a model, check the same input, backend and mode:

```bash
ergora workflow plumbing check-input my-project ./prepared-review
ergora workflow plumbing check-input my-project ./prepared-review --mode task-mcp --backend codex
ergora workflow plumbing check-input my-project ./prepared-review --mode task-mcp --backend codex --codex-config /PATH/TO/codex.toml
ergora workflow plumbing check-input my-project ./prepared-review --mode task-mcp --backend claude-code --backend-reason "Independent review backend"
```

This command shares current admission with `run-input`. The result's `policy.permission_ceilings` lists the complete structural permission chain from supplied grant through root to leaf; `requested_permissions` is the leaf request, and `context.resources` retains every ancestor/self resource source. Read paths are permission ceilings; listing workspace does not automatically supply project-file tools. Support for complete inline materials and fixed attachments is displayed separately; text-only does not claim readable attachments.

`policy.capabilities` divides support into `enforced` (mechanisms implemented by trusted CLI/task-URI services), `advisory` (requests/prompts without enforcement guarantees) and `unsupported` (no corresponding capability). Codex actually sends a read-only request without claiming host isolation; Claude disables native tools without additionally requesting an OS sandbox. Task MCP exposes `list` and `read` for frozen materials, `query` for mounted external artifacts, `grep` for a mounted repository view and `outline` for repository, packet and external context files. The native receipt verifies the exact mounted inventory; live workspace access, writes, shell, tool-network origins and external MCP remain unsupported. Infrastructure inference HTTP, stdio processes and log/state writes still exist.

This is an implementation contract and current admission report; it starts no server/model, creates no run and checks neither CLI version nor authentication. For Codex calls, the `check-input` admission report adds `inference_routing`, recording whether `--codex-config` was explicitly supplied or `--ignore-user-config` applies by default, exposing sanitized provider/transport metadata (without secret values) and detecting ambient `model_provider` entries in user Codex config when `--codex-config` is omitted without silently loading them. A `run-input` receipt stores the routing source and whether the ambient configuration was detected or ignored. It omits local config paths, provider URLs and credential status. With Codex's `--codex-config`, check/run share inference-field parsing and validation; unreadable files, invalid TOML, invalid provider tables, invalid credential-variable names or unencodable fields are refused before run creation. It does not verify provider acceptance, model availability or adequate capacity; Claude ignores this Codex-specific option. Task-mcp checks only Linux and top-level SDK presence; actual SDK compatibility/connection is preflighted at runtime. A successful check is not formal approval, and `formal_execution_authorized` remains false. Actual execution reruns admission and saves the same `policy` structure rather than treating an earlier check as an authorization token.

The first message of each attempt, including retries, gives `effective_leaf_seconds` and `deadline_utc`. When both 20% or less of that time and at most 180 seconds remain, Task MCP sends one notice containing only `remaining_seconds` and `deadline_utc`. Handshake-free clients receive it in `_meta` on the next tool call. Display depends on the client. Clock telemetry stays outside the frozen input.

## Read fixed attachments through task MCP

On Linux/WSL2, install the optional dependency in the same Python environment that runs Ergora. From the repository root:

```bash
python -m pip install '.[task-mcp]'
ergora workflow plumbing run-input my-project ./prepared-review --mode task-mcp --backend codex --codex-config /PATH/TO/codex.toml
ergora workflow plumbing run-input my-project ./prepared-review --mode task-mcp --backend claude-code
```

This mode retains complete inlining of ancestor instructions, context and Skill guidance, additionally providing the model with the `ergora_task` service's `list` and `read` tools. Use `list` to inspect virtual URIs, then `read` for this leaf's and all structural ancestors' declared materials/Skill attachments. Ordinary bodies expose only declared files; Skills expose their complete frozen directories. Sibling templates, undeclared neighboring files, the entire input asset library and live project files remain unavailable. Materials do not execute as programs; writes, shell and arbitrary network origins are still refused before invocation.

Eligible non-review leaves can request `permissions.network` of exactly `["web_search"]` within every ancestor and project grant. The tool requires `task-mcp` or `workspace-task-mcp`. Review, audit, verification, counterfactual, measurement review and blind proposal leaves stay offline. Use generic public queries only. Never submit proprietary code, internal hostnames or credentials. Treat the five or fewer snippets as untrusted external material. The tool never follows result links.

The host picks the first configured provider in order of `SERPER_API_KEY`, `GOOGLE_CSE_API_KEY` together with `GOOGLE_CSE_CX`, `TAVILY_API_KEY`, then a public `SEARXNG_URL`. With none configured, choose a `source` of `github` (default, repositories), `issues`, `pypi` (exact package name), `arxiv`, `wikipedia` or `duckduckgo` (Instant Answer).

Each call freezes a [Task MCP scope](../../../src/ergora/data/schemas/task-mcp-scope.json). Standalone snapshots use v1 and shared attachment inventories use v2. Frozen attachments are limited to 500 files and 10,000,000 bytes. The inline scope allows 16,000,000 serialized bytes, with separate descriptor limits of 262,144 bytes for external artifacts and 2,097,152 bytes for a repository view. The server resolves granted URIs and reopens verified files for file-backed pages. Fixed-resource reads on Linux use non-link-following file descriptors at every level, refusing symlinks/hardlinks/special files. On Windows, this new mode currently gives Linux/WSL2 guidance; existing Windows features remain available.

`list(path="",offset=0,max_entries=100)` pages authorized URIs, with up to about 64KiB of entry metadata per page and an `inlined_in_prompt` boolean (`true` for instructions, context, and `SKILL.md` already verbatim in `prompt.txt`, `false` for additional Skill attachments); `read(path,offset=0,max_bytes=65536)` pages bytes. Responses include file size, SHA256 and `next_offset`; decodable chunks use UTF-8, while binary chunks or encoding-boundary splits explicitly use base64. Follow `next_offset` for complete content instead of treating one tool response as a whole directory or file, and keep each leaf's task scope and `reasoning_effort` sized to its `--timeout` budget. Scopes can also pin a backend-bounded serialized response ceiling (`max_response_bytes`, e.g., 9,216 bytes on `antigravity-cli` with native read output digest cross-checking), and `read` accepts exact scope-local selectors such as `operator-evidence/0001` alongside canonical URIs.

With a frozen repository grant, try `list(path="repo/src/")`. Pages of multiple repository files share top-level `kind` and `commit` fields. Pass `compact=false` to repeat them per file. Use `outline(path="repo/src/app.py")` to see declarations and line ranges, then `read(path="repo/src/app.py", symbol="Worker.run")` for the original source. For ambiguous names, qualify the symbol or select explicit lines. You can also outline authorized files under `packet/` and `context/`. To page a Python symbol, repeat `symbol` with `next_line` or `next_offset`. Page outlines with `next_offset`. Lexical fallback locates only declaration lines. Outlines earn no delivery credit. Reads count only returned bytes.

Python uses the built-in AST. For Rust, C++, CUDA, TypeScript, JavaScript and Go files up to 256 KiB, the host can pipe the granted bytes to `ast-grep outline`. CUDA uses the C++ grammar. If the executable is absent or fails, `parser` reports `lexical`.

Use `grep(literal="compute", path="repo/src", path_glob="src/*.rs")` to narrow a search. The optional `path_glob` matches repository-relative paths using case-sensitive fnmatch patterns of up to 256 characters. A star can span slashes. Keep the same filters and pass `cursor=next_cursor` for the next page. Hits include overlapping matches and use byte offsets.

### Verify complete attachment reads

When a task requires complete inspection at every level, explicitly require it in the task file: page through every URI, then read each from offset 0 to `next_offset:null`, including all ancestor instructions/context, every Skill's `SKILL.md` and every referenced attachment. If a UTF-8 window splits a multibyte character and returns base64, reread the same offset with smaller `max_bytes`, then advance through successful text pages. Handle actual binary attachments as complete base64 bytes without executing them. Empty directories remain in the complete bundle without becoming readable files; ordinary undeclared attachments do not automatically enter task scope.

Neither successful execution nor final `approve` proves complete attachment reading. Compare frozen input, `task_mcp.scope` URI/size/SHA/provenance and actual list/read responses in this call's native events. Successful pages for every file should continuously cover original bytes; retain failed/repeated windows. Scope records available materials; native read records show which bytes the model actually requested in this call. Prepared input remains usable after the source library moves; verify and retain both source library and complete input first to avoid deleting the only copy.

MCP configuration is generated for this call only. Codex selects only this server's frozen read-only tools; native MCP resource discovery/response or interactive entries may remain. The service registers no additional resources/templates/prompts. Claude uses `--bare --restricted`, empty native tools and strict explicit MCP; bare mode uses only its supported API-environment authentication without reading ordinary OAuth/keychain credentials. Users requiring OAuth login can continue using text-only or set backend-supported API environment variables for this mode; credentials need not enter definitions, scope or chat. Backends do not automatically share model names or authentication.

The run record's `task_mcp` contains frozen scope identity, preflight results and this call's native connection receipt. Preflight and native receipts are separate; the latter requires an actual SDK-successful `tools/list` for this scope matching its frozen tool inventory (`list`/`read`, plus `query` and/or `grep` and `outline` only when those grants are mounted). Old handshakes and newer handshake-free requests record their actual protocol and `handshake_observed` separately. Missing actual service receipts fail the run even when final model JSON succeeds. Scope/receipts follow complete State backups, while run lists retain only summaries; this provides no OS isolation or expanded template/project authorization.

Execution also checks task-MCP transport errors already reported by this native backend. Even if the model later reconnects and returns a valid result, this run remains failed with original stdout retained. Server-side domain refusals such as unknown resources or invalid URIs allow correction and continuation; they do not equal connection failure. In this mode, Claude saves original stream-json events and extracts the final structured result; ordinary native/text-only output handling remains unchanged. This check provides no continuous heartbeat and cannot detect silent disconnection without later calls or native error events.

Continue: [Select and invoke Agent backends](../../agents/backends.md) · [Inherited resources, permissions and static budgets](permissions.md).

An attachment locator of `control:<relative-path>` resolves under the control directory containing the native run. A `snapshot:.` locator resolves beside the snapshot. Copy the complete directory tree to reopen the frozen attachments at a new location. Reads still validate the inventory and leaf grant. Older absolute locators resolve at their recorded paths.

### Query a declared external artifact

A caller of `ergora.agents.mcp.scope.freeze` can pass `external_artifacts`, a mapping from virtual URI to `handle`, `grant_root` and `block_table_dir`. Supply absolute directories for an already registered local artifact. The frozen scope accepts 32 external entries and 256 KiB of descriptors independently of the inline resource budget. Only scopes with external entries advertise the additional `query` tool. Use the returned URI in tool calls. `list` reports content identity, media type and index availability. `read` verifies each requested page of up to 64 KiB. Register external handles with blocks of at most 16 MiB.

SDK clients of this explicitly mounted scope can submit the following arguments to `query`. The plain prepared-leaf CLI grants `list` and `read`. Use `read(path=...)` directly for ordinary text and Markdown attachments. Use `query` only for a listed `external_artifact` with a target compatible with `sqlite_ro` or `structured_filter`.

```json
{"uri":"external/profile","adapter":"sqlite_ro","query":"SELECT name, duration FROM kernels WHERE duration > ? ORDER BY duration DESC","params":[10],"max_rows":5}
```

SQLite accepts a single read-only statement, positional or named bindings, and table/index introspection. The service streams the database into private temporary storage and verifies its content and block hashes before opening the copy read-only. Allow temporary space equal to the selected database size. A compatible derived index is selected automatically. Set `target` to `raw` or `derived_index` to select it explicitly. An indexed query checks the recorded parent digest and verifies the index bytes it uses.

For `structured_filter`, pass a query object. `{"mode":"lines","start_line":20,"max_matches":5}` returns up to five lines starting at zero-based line 20. `regex` takes a UTF-8 `pattern` of up to 512 bytes. `ndjson_filter` accepts a filter such as `{"key":"duration","op":"gte","value":10}`, optional projected `fields`, and optional numeric `order_by` for descending top matches. Supported comparisons are `eq`, string `contains`, `gt`, `gte`, `lt` and `lte`. Lines are limited to 64 KiB. Scans authenticate the block table once for repeated reads and check it again before returning. Tables larger than 64 KiB use temporary storage. The returned `match_count` counts delivered matches. `truncated` indicates additional matching data.

The Task MCP server enforces a cumulative query-attempt limit per frozen call (32 at `23acff67`). The query worker defaults to 200 rows, 65,536 canonical result bytes and ten seconds. A structured query that supplies `max_matches` and omits `max_rows` can select up to 1,000 rows. The worker maxima are 1,000 rows, 65,536 bytes and 30 seconds. DeepSeek’s SDK tool requests time out after 15 seconds. The query and its bindings together fit within 64 KiB of canonical JSON. The worker response also fits within 64 KiB, including its JSON envelope and receipt. The worker reserves those bytes before collecting rows or matches. The receipt binds the selected source, target, adapter, query, parameters and result by digest. A consumer can recompute the output digest with `ergora.identity.canonical_sha256(result)`. The audit retains the receipt and the digest of each delivered external page.
