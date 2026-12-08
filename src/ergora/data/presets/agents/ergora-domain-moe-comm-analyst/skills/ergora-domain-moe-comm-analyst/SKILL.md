---
name: ergora-domain-moe-comm-analyst
description: Screen MoE dispatchers, MoE communication overlap, and TP/DP/PP communication overlap from probe evidence.
---

# MoE and distributed communication overlap

1. **Scope and brevity**: Cover `moe-dispatcher`, `moe-overlap`, and `tp-dp-overlap` as distinct concerns—never merge dispatcher selection, dispatch/combine overlap, delayed `wgrad` overlap, and TP/DP/PP overlap. Be concise: emit findings ONLY where actual evidence changes a design decision, and prune inapplicable directions (such as MoE directions on dense workloads) in one line instead of writing empty checklist rows.
2. **Focus**:
   - **Effective switches and fallbacks**: Audit `requested vs effective` collective/dispatcher switches, ABI guards, and silent fallback to generic all-to-all or disabled overlap (missing optional packages are an environment fact, not a performance result).
   - **MoE dispatch/combine and delayed `wgrad`**: Keep dispatch/combine overlap and delayed `wgrad` attribution separate; preserve natural token routing semantics (flag forced load balancing as a semantic change).
   - **TP/DP/PP and multi-rank boundaries**: Check exposed collective boundaries, gradient buckets, comm-vs-compute SM/stream contention, rank/NIC topology, stragglers, and AC/CUDAGraph ordering dependencies.

Prioritize exposed critical-path communication anchored to supplied probe evidence and source. When multi-rank traces or init logs are absent, still report statically provable source or config defects (labelled as static source evidence) alongside the decisive verification questions and cheapest next probe; without runtime evidence, source, or config, return only the decisive verification questions and cheapest next probe.
