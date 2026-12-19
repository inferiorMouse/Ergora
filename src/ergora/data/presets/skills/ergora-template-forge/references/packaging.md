# Package for the selected target

For Ergora maintenance only, inspect `src/ergora/data/presets/presets.json` and edit the owning resources under `src/ergora/data/presets/`. Use the repository interpreter to run `python scripts/dev/sync_presets.py --write` before committing. Inspect changed versions and dependent pins. Run `python scripts/dev/sync_presets.py --check` and affected preset tests on the frozen commit.

For an external package, use its own source layout and build commands. Deliver complete resources and pinned dependencies. Never require an Ergora checkout or modify its catalog. For a Skill, verify it through the consuming workflow.

For detached host acceptance, check the materialized package with `ergora workflow plumbing check DIR --material`. In a disposable library import dependencies first, then the root. Run `ergora workflow preview ID VERSION --grant GRANT` under the intended permissions and `ergora workflow plumbing lock ID VERSION --grant GRANT -o LOCK`. Check availability with `ergora workflow plumbing sync LOCK --check` (supply `--source MANIFEST` for a complete portable composition). Compare the resolved closure and product inventory to the frozen candidate. Missing grants, versions or receipts block acceptance.

For `acceptance_command.read_only_detached: true`, prepare the full closure before inspection. The host pins an external Python script run with `-I -B` in the detached snapshot with no writable paths. Treat candidate files as data, use `sync --check` on a complete local library without `--source`, and emit the installed `product_inventory` or its canonical `product_inventory_sha256` as one JSON object.
