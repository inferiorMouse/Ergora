# Modality Quality Oracles, Metric Hygiene & Owned Teardown

*Reference clues only — verify against the frozen serving contract and pinned external verifier.*

## Modality-Specific Quality Oracles

- **Text**: Verify deterministic greedy parity or bounded logit KL divergence on frozen prompts plus held-out task quality; silent attention, RoPE, or quantization kernel fallbacks often pass smoke prompts while degrading held-out accuracy.
- **VLM**: Run grounded question-answering on held-out images covering image tiling, patch projection, and multimodal token alignment.
- **ASR**: Measure word error rate (WER) on held-out audio slices across length and noise buckets; check timestamp/VAD boundary drift.
- **Diffusion**: Compare matched-seed perceptual and distribution metrics across an adequate sample count; single-image visual checks cannot certify denoising or scheduler changes.
- **Missing oracle = unqualified**: Never certify an admitted modality without its pinned oracle result.

## Metric & Cleanup Hygiene

- **Singleton outputs**: TPOT is `(t_last - t_first) / (output_tokens - 1)` and is undefined when `output_tokens <= 1`. Record singleton count explicitly; never fabricate zero TPOT or divide by zero.
- **Zero-goodput and timeout accounting**: Include failed, dropped, and timed-out requests in error rates and bucket denominators. Zero goodput in any required bucket fails the arm even if other buckets improve.
- **Owned service teardown**: Track owned service UID, process group, worker PIDs, bound port, and GPU allocation. On completion, failure, timeout, or STOP, drain, terminate, and reap only owned processes and verify listener and GPU-context release; never kill a busy foreign endpoint.
