# 2. When Rules Accumulated

English · [简体中文](../zh-CN/chronicles/02-rule-accumulation.md) · [Documentation](../README.md) · [Design overview](../design/overview.md)

*The Rules We Deleted*

We were removing arbitrary limits when we wrote another one. A test now required a rendering to fit in **450 bytes**. Nearby assertions fixed the inventory at exactly 18 tools and checked the wording of the advice. We deleted them in `d088417e` on 18 December 2026. The embarrassing part was how reasonable each test had looked in isolation.

## What a passing check bought us

[ADR 0007](../architecture/decisions/0007-agent-harness-and-two-tier-documentation.md) had a real concern. Every new paragraph in an always-loaded guide competes with the next task. By 14 December, `321bbbdd` and `5e8f6fc3` had made module size and prompt bytes enforceable. A reviewer could tell that a file had grown. The count couldn't tell us whether moving half a function into a different file would make it easier to change.

On 17–18 December we tracked ten families of retired rules. We looked for the failure each was supposed to prevent in live Codex and Gemini work. These were observations after removal, with uneven tasks and roles, so we cannot attribute every difference to the deletion.

| Retired check | What we saw |
|---|---|
| R-01 file size and R-02 branching ceilings | Writers consolidated shared work. Observed functions had McCabe complexity 1–6. We saw too little comparable multi-file authorship by Gemini to generalize. |
| R-03 exact test baselines and mock restrictions | Short tests could still have unstable fixtures or accept the wrong exception. Reviewers found both kinds of defect. |
| R-04 Skill bytes, headings and repeated text | **Partial regression.** Long answers and malformed JSON survived. |
| R-05 exact prose, bytes and verdict vocabulary | **Partial regression.** No change request based solely on P2 findings in the large review. Elsewhere we saw overclaimed numerical guarantees and a verdict spelling the consumer couldn't use. |
| R-06 document caps and compulsory status updates | No unsolicited growth in this sample. Long-term accumulation remains open. |
| R-07 compulsory reads from start to end | Across the writable controls at `d088417e`, reviewers read 12/12 changed files fully. In the large review, 13 supporting citation segments were only partially delivered. |
| R-08 separate planning, single changes and automatic stall stops | Both short workflows reached review in the optimization trial. Neither workflow with a separate planner did. |
| R-09 fixed graph shape, dependency retention and single-hunk repairs | Both families proposed structural repairs. One template later passed host comparison and blind audit. |
| R-10 exactly two dependencies and permanent bans on retired names | No gratuitous additions in the initial sample. The fixed list would later have blocked maintained HTML libraries. |

## The digest was right

In a read-only exercise on 18 December (`8fa1c5b4`), both authors found a planted defect in a host check. Both read the evidence. **Neither resolved a single reference.** One author annotated a URI. Another prefixed a digest with its algorithm. The recipient compared strings literally.

We kept the resolver strict and added one sentence asking for short prose, explaining where commentary belonged and how to copy the granted URI and bare digest. The prompt grew from 8,197 to 8,438 bytes.

| Author | Markdown bytes before → after | Resolved before → after |
|---|---:|---:|
| Gemini xhigh | 13,302 → 5,541 | 0/5 → 5/5 |
| Codex xhigh | 2,665 → 1,609 | 0/5 → 5/5 |

One rerun per author cannot show that brevity caused the recovery. We had finally told the authors what the reader actually consumed.

We restored **none** of the ten hard gates. The [Skill diagnostic](../../scripts/dev/sync_presets.py) flags repeated paragraphs and files above 10 KiB for inspection. Permissions, exact identities, numerical limits and machine-readable contracts remain enforceable. After a model or client change, repeat the exercise with and without the hint, swap the writing roles and score correctness, resolution and cost separately. A hint that stops helping can go too. [Current governance](../design/interfaces-governance-and-rsi.md)

[Next · 3. Context and Large Reviews](03-context-and-review.md)
