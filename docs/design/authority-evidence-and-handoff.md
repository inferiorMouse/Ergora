# 6. Evidence, authority and human decisions

English · [简体中文](../zh-CN/design/authority-evidence-and-handoff.md) · [Documentation](../README.md) · [Design overview](overview.md)

A report can be well formed, cite every source correctly and still draw the wrong conclusion. In a December 2026 distributed-training diagnosis, **28 of 28 references resolved** while the causal explanation was wrong. That observation concerns one report. With stronger models, retest diagnosis against independent controls and score citation accuracy separately. The logical gap between locating evidence and proving a cause remains.

## What M3 protects

M3 is the boundary between persuasive text and actions that require authority. A writer can propose a patch, a reviewer can recommend acceptance and a summary can point to a promising speedup. The host checks who produced the observations, which candidate they concern, which contract applies and who may act on them.

| Question | Evidence that answers it | What remains open |
|---|---|---|
| Did a reference resolve? | [`verified_refs`](../../src/ergora/definitions/evidence_report.py) requires resolved sources and no unresolved references against the available original evidence. | Does the source support the inference? |
| What reached the client? | An authenticated tool audit records delivered ranges. | Did the reviewer understand the important lines? |
| Did review approve? | [Reopened receipts](../../src/ergora/autopilot/attempts/_completion.py) bind reviewer membership and verdicts to the frozen manifest. | Did the candidate pass the required checks? |
| Was the gain real under the contract? | Authenticated, comparable, paired measurements with verified quality. | Is this action authorized now? |

A successful process exit contributes no reviewer vote. The automatic review predicate requires a nonempty set of required reviews. Zero reviewers, advisory-only reviews or missing required verdicts cannot establish `all_reviews_approved`. A valid request for changes records dissent. An incomplete response leaves a contract gap.

## Protect the reviewer's first look

[Experiment evidence](../../src/ergora/evidence/experiments.py) distinguishes `host_observation`, `writer_submission` and `writer_commentary` by producer. Blind disclosure filters the view before making previews, indexes and grants. The initial reviewer can inspect host observations and an opaque inventory of raw submissions. Specific supplemental reads are auditable. Author commentary stays out. This limits persuasion through filenames and summaries while keeping raw observations available for investigation.

The same distinction applies to operator submissions. For a `measured-adoption` review, [admission](../../src/ergora/autopilot/inputs/_admission.py) rejects missing frozen material. With `operator_attestation`, SHA-256 protects submitted bytes and reviewers can evaluate methodology and reported results. This path currently records `measured_adoption_eligible=false`. It lacks trusted training runner and quality readback with live acceptance authority. Adding another signature to the prose would leave that gap intact.

The [optimization trial path](../../src/ergora/autopilot/policy/trial_custody.py) separately authenticates the original operation, candidate and comparison policy. A promotion-eligible gain requires distinct candidate and comparator commits, paired unprofiled samples, matching scientific conditions, quality and confirmed cleanup. Incomparable results cannot count as verified non-improvements. Missing cleanup also requires reconciliation.

## Which signals can interrupt work?

| Signal | How to interpret it |
|---|---|
| [Test hygiene](../../src/ergora/review/hygiene.py) | `authority_effect="none"` points the reviewer to a suspicious change, such as a weakened assertion. Investigate the behavior before raising a blocker. |
| [`_patch_history`](../../src/ergora/autopilot/prompts/_patch_history.py) | A plain prompt notice reports consecutive rounds of net growth on paths cited in revision feedback. It has no serialized authority field and cannot compel a rewrite. |
| [`host_summary.md`](../../src/ergora/autopilot/workspace/receipts/evidence.py) | The host seals the original diagnostic bytes with `authority_effect="none"`. A clock or memory observation can guide investigation. This member cannot fill a required promotion evidence slot. |

If a frozen comparison rule appears defective, a writer or reviewer can submit an `assumption_challenge`. Only authenticated contradictory controls tied to an eligible rule, contract and candidate can open a hold. An unsupported challenge remains advice. The operator can retain the verdict or apply a predeclared replacement tolerance. Amendment preserves the old observation, versions the contract and allows regrading or a matched remeasurement within the remaining budget. Safety failures cannot be waived this way.

## How a human decision survives a crash

Specialized checkpoints share a [`decision_card`](../../src/ergora/autopilot/state/_checkpoints.py) containing the binding, `kind` and `allowed_actions`. The pause can also offer general actions such as abort. The CLI and console present the recorded choices. The host validates the request.

| Card kind | Specialized actions | Effect |
|---|---|---|
| `triage_short_circuit` | `continue_specialists` | Release skipped specialists in the same round while preserving the original objection. |
| `assumption_challenge` | `amend_contract`, `reject_challenge` | Decide what happens to the held candidate and rule. |

The `decision_id` binds run, sequence, round, node, phase and card. After interruption, replay of the same committed request can complete missing event entries without spending the decision twice. Conflicting parameters or a substituted card fail validation. A free-text “approved” has none of those bindings.

## What a sealed offline handoff proves

[Export and inspection](../../src/ergora/autopilot/handoff.py) check original run evidence. The [receipt verifier](../../src/ergora/autopilot/exports/_handoff_receipts.py) reopens the manifest and leaf receipts, verifies the terminal decision and checks applicable trial history. Owner-backed exports require human final acceptance. Editing a cached report cannot manufacture an approval.

A `training-experiment` or `development-work` handoff binds the run, manifest, preview, acceptance report and receipts with cryptographic digests. Offline evidence verification recomputes the packet and referenced file hashes. Compare against a trusted original digest. A self-consistent replacement can carry its own hashes, and a hash alone authenticates no signer.

The export and verification result both carry `execution_authorized: false`. The receiving project decides whether to authorize a Job or check. After an uncertain send, [recover the original operation](storage-and-identity.md). Re-exporting evidence cannot create a new attempt. [Handoff tests](../../tests/test_autopilot_handoff.py) · [CLI reference](../reference/cli.md)
