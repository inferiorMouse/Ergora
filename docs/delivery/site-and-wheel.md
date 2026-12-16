# Bilingual site and wheel qualification

English · [简体中文](../zh-CN/delivery/site-and-wheel.md)

## Linux test groups

Four local HTTP test servers now poll every 10 ms. An initial run on shared temporary storage missed a cancellation deadline and skipped four cases without FastAPI. With the CI extras and default temporary storage, the same 121 review association, issue writeback and research tests passed before and after the change. Wall time fell from 87.315 to 27.860 seconds. The pytest phase log measured 53.922 and 0.775 seconds of teardown respectively.

The W0 report for `0f2e0d36` gives 25 module totals, two rounded to tenths. A 16-shard run of the other 64 modules passed 2,169 tests and skipped nine. We scaled those timings to each original group's remaining time, using W0's reported benchmark CLI share and preserving the 30.04-second TUI case. Assigning the longest remaining file to the lightest group projected 939.40, 939.31, 939.39, 939.28, 939.34 and 939.39 seconds for groups 0 through 5 before shutdown savings. Hosted timings remain unverified.

All 89 files and 4,830 collected test IDs appeared exactly once. Ruff passed. Local source checks passed 191 governance, architecture and CI tests, 161 tests across the four selected suites, 95 tests in five other modules sharing the issue server and the separate memory HTTP test.

## Integrated guides and installed wheel

The operator guides now cover specialist proposal handoff, explicitly granted benchmark Jobs and candidate checks. The site contains 80 English and Chinese page pairs. The local qualification bundle identifies the committed source and exact reproducible wheel used by every Linux test group.

The source governance, architecture and terminal-demo suites passed all 78 cases. The strict build rendered 80 pages per language. The audit verified the language alternates and every local link and fragment. Vale reported zero alerts. Installed-wheel qualification compares the complete collection against six Linux groups using the same wheel. The candidate-bound bundle records their individual results and the final verdict.

At `2659786c`, two independent builds produced the same 310-entry wheel with SHA-256 `5774bb43bb74bfa41d350b3185588305c5f1406e2e41d4d3159b1efc6c2724b2`. All six Linux groups passed. The 3,340 passes and 22 skips accounted for every one of the 3,362 collected tests, with zero failures and no overlap. Ruff and Pyright exited successfully. A separate fresh install verified the five presets, both Autopilot flags, retrospective help and lazy Job providers. The delivery-record update uses the same build epoch, `SOURCE_DATE_EPOCH=1796473492`, to rebuild and qualify these bytes at the final commit.

Comparing article links by their corresponding headings identified 17 guides with different section targets. After aligning the links, all 80 pairs agreed on local page and section destinations. The rendered site resolved 21,566 local references, including 4,896 fragments.

## Earlier qualification at `67e8f233`

That candidate pairs the operator guides with the integrated graph, attachment and retrospective interfaces at `67e8f233`. Its local qualification bundle binds the candidate commit, single wheel digest, Linux collection and static checks. [Qualification procedure](../architecture/testing.md)

Source governance and architecture checks passed 79 cases. Strict MkDocs rendered 87 page pairs. The rendered-site audit resolved every local page, asset and fragment reference. Vale reported zero alerts. The candidate-bound bundle records the installed-wheel verdict and group coverage.

At `4bfed086`, both builds matched and the fresh install passed the CLI, five-preset and lazy-import smoke checks. The public naming check flagged two batch variables and a comment in the parallel-recovery fixture. The correction uses the scheduler’s batch terminology and preserves every original test node ID.

## Graph input verification and Supervisor shutdown

On native Windows, repeated receipt checks walked and recompiled the same frozen graph. Shared input staging now starts from the manifest verified for the current dispatch batch. Each independent inspection still checks the complete tree before and after verification. Static compilation can be reused when the path, content digest, executable bits and directory list match. Admission, attachment pins, leaf grants and original receipts retain their own checks. Bounded descriptor reads size the first read to the file and check any growth against the original limit. On CPython 3.12.11, a 4 KiB read with a 10 MB limit took 9,810 bytes of peak traced memory, down from 10,005,714.

Supervisor shutdown now observes socket and PID cleanup through the original deadline after a lost reply, a shutdown fault or an initially unconfirmed observation. The service issues at most one shutdown RPC and confirms only after both files disappear. Four deterministic cases reproduced the early exits on `8166a787`, including the stale PID case. The corrected service passed all four cases and the original real-Supervisor test with its five-second timeout.

On Linux with CPython 3.12.11, the six OOM and specialist benchmark cases took 254.56 seconds on `8166a787` and 89.17 seconds after the corrections. File opens fell from 694,824 to 304,102 and inventory member hashes from 386,620 to 198,778. The OOM case that dispatches the diagnostic took 10.72 seconds, down from 26.52. The ceiling case took 34.11 seconds, down from 114.64. Each timing includes setup and teardown. Open counts cover Python pathname opens in pytest and its worker threads, excluding directory descriptors and child processes. Native Windows timing requires a hosted run of the corrected source.

During source qualification, the handoff fixture temporarily removed the owner receipts while a scheduler thread read the checkpoint. The fixture now holds the state lock through removal and restoration so the native launch guard sees the injected loss. Both marker variants verify that the backend was never invoked.

The eight selected source suites passed 707 tests on Linux, with one platform skip. Additional package, manifest and Windows fixture checks passed 65 tests, with five native Windows skips. Ruff passed on production and test code. Pyright passed on production code and all five modified test files. The wheel provenance records the committed source, build toolchain and artifact digest.

## Historical qualification recorded in `752be9c4`

The English and Chinese guides describe the same graph, job, experiment and candidate-check interfaces. The module map enumerates the 15 packages and four allowed cycle edges. Historical implementation evidence remains bound to its original revision.

The local qualification builds twice from the committed source, compares wheel bytes, and runs the registered Linux groups against that single installed wheel. The external qualification bundle records the exact commit, digest, group outcomes and collection coverage. [Verification procedure](../architecture/testing.md)

The source governance and architecture suites passed all 79 cases. The strict build rendered 87 page pairs with both home pages in their selected language. The local link audit checked pages, assets and fragments. The terminology check found no glossary violations. These site checks precede the installed-wheel run.

### Installed-wheel fixture correction

At `802b8ac0` the two builds matched, but six tests failed across three Linux groups. Collection covered all 3,848 nodes exactly once. Two tests exposed the parent environment's optional SDK to an isolated child. Four launcher cases linked to a copied virtual-environment binary that could not locate its standard library under an alias. The corrected fixtures expose only the Ergora package to the child and link launcher aliases to the base Python executable. All 13 affected cases passed against the installed package and from source. The final qualification bundle records the complete rerun against the corrected commit.

The CI launcher disables pytest's checkout cache during wheel verification. All 71 launcher tests passed.
