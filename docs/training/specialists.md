# Select an optimization specialist

English · [简体中文](../zh-CN/training/specialists.md) · [Documentation](../README.md)

## Choose by access and evidence

| Need | Preset | Who sees what |
|---|---|---|
| Test a change against a measured incumbent | `training-optimization-loop` | `root/execute` works in the granted worktree and reads prior measurements. `root/review` checks the captured candidate independently. |
| Get a proposal independent of previous trials | `training-optimization-fork` | `root/propose` sees the brief without the workspace, trial history or shared cases. `root/calibrate` owns measurements and the trial budget. `root/review` reviews the candidate. |
| Explain existing evidence without editing or running a workload | `evidence-report` | Give `root/author` the original material and select `--leaf-skill root/author=ergora-optimization-report`. [Report limits](../review/evidence-reports.md) |

Use the fork when prior attempts could bias the proposal. If the next decision depends on inspecting live source or measurements, use the ordinary loop. For an external experiment owner, [hand off a reviewed proposal](proposals.md).

## Prepare a comparison

Pin a clean worktree, workload, baseline, quality criteria, budget and stopping rule before [starting trials](../operations/autopilot.md#optimization-trials). Both optimization executors include `ergora-training-flow-map` to trace dependencies and state lifetimes.

For memory pressure compare live allocations, reserved memory and peaks per rank. For throughput separate input stalls, communication and compute. Collect profiles outside timed windows. Check numerical parity and restart behavior before attributing a gain. [Bound rounds and Jobs](controllers.md)
