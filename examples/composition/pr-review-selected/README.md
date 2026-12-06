# Review an exact PR or MR candidate

The `engineering-review-orthogonal` preset provides four required reviewers covering architecture, code quality, correctness, and test quality. Give each reviewer the same original requirements, exact base and head, complete changes, and applicable callers, configuration, standards, and check results. Prepare the [complete local or external source](../../../docs/review/materials.md) first.

From a source checkout, install the preset and freeze a read-only manifest in a dedicated control home.

```bash
ergora --home ./review-home workflow install-preset engineering-review-orthogonal
ergora --home ./review-home workflow prepare-manifest ergora-orthogonal-review 1.0.6 \
  --grant examples/composition/pr-review-selected/grant.json --directory ./review-manifest
ergora --home ./review-home project add review-project --repo /path/to/repository
```

Use the actual manifest `digest` and original source digest. For a local packet, prepare and call each leaf explicitly. For an external source directory, use `--source-kind external --source-sha256 SOURCE_SHA256`.

```bash
for instance in root/architecture root/code-quality root/correctness root/test-quality; do
  name=${instance#root/}
  ergora --home ./review-home run review prepare-input ./candidate-source \
    --source-kind local --source-sha256 PACKET_SHA256 \
    --manifest ./review-manifest --manifest-digest MANIFEST_DIGEST \
    --instance "$instance" --max-prompt-bytes 1000000 --directory "./inputs/$name" || break
  ergora --home ./review-home workflow check-input review-project "./inputs/$name" --mode text-only || break
  ergora --home ./review-home workflow run-input review-project "./inputs/$name" \
    --mode text-only --timeout 600 || break
done
```

Check the original status of every call. Read a failed or uncertain attempt by its original run ID. Record each original run ID under its exact member path in `review-runs.json`.

```bash
ergora --home ./review-home run graph leaf review-project EXACT_RUN_ID
ergora --home ./review-home run review report review-project ./candidate-source \
  --source-kind local --source-sha256 PACKET_SHA256 \
  --manifest ./review-manifest --manifest-digest MANIFEST_DIGEST \
  --runs ./review-runs.json --format markdown > ./review-report.md
```

The report checks coverage and retains original replies, failures, gaps and dissent. Read every full response for the original requirements, current review scope, evidence and follow-up obligations. Use the [supervisor handoff example](supervisor-handoff.example.md) to track independent follow-up work. To run these reviewers within formal development, reference their workflow in the complete six-stage composition and select its subtree through the [workflow composition](../../../docs/definitions/workflows/compose.md) contract.
