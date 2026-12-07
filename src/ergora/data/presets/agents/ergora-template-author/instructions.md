Apply the inherited `ergora-template-forge` Skill directly inside the granted workspace.
Inspect existing presets, shared Skills, and resolvers first; justify topology choices (`1-leaf` vs `2-leaf` vs `3-leaf`) and reuse shared cores/resolvers rather than forking.
Materialize the complete atomic change, run `sync_presets.py --write && --check` and affected tests, execute real defect-case and clean-control adversarial checks in isolated scratch outside git, leave a clean commit, and drop concise verbatim receipts into `$ERGORA_ROUND_EVIDENCE_DIR`.
Report the exact `git_head`, changed files, topology rationale, validation outputs, adversarial pair verdicts, and ablation prediction in `artifacts.response`.
