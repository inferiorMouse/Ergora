# Third-party sources

Ergora-authored code and documentation are licensed under
[Apache-2.0](LICENSE); see also [NOTICE](NOTICE). Third-party material retains
its original license and notices. The root license does not relicense the
components below or grant a license to material of unresolved provenance.

## Bundled browser component

`src/ergora/data/console/vendor/cytoscape.min.js` is Cytoscape.js **3.33.1**,
from [cytoscape/cytoscape.js](https://github.com/cytoscape/cytoscape.js),
distributed under the MIT license. Copyright 2016–2025 The Cytoscape Consortium.
The original header is retained, and the complete license is in
[CYTOSCAPE-LICENSE.txt](src/ergora/data/console/vendor/CYTOSCAPE-LICENSE.txt).

## Check sources

The fixed-check process monitor derives from the previous reference distribution.
Its original file inventory and source archive are recorded in revision
`7f691a2a`. The monitor retains its original provenance and license status.
The Temporal CLI used for integration tests is pinned in [the CI declaration](scripts/ci/temporal-cli.json).

## Optional dependencies and tools

FastAPI, Uvicorn, PyYAML, and other SDKs are installed from their
own distributions. Codex, Claude Code, ReMe, and optional agent tools are not
relicensed or bundled by naming an adapter. Consult each installed package or
upstream repository for its license and notices. Authentication, model access,
and any model or GPU charges are configured by the operator.
