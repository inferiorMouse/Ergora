# Graph decisions and durable waits

English · [简体中文](../zh-CN/improvement/campaigns.md) · [Documentation](../README.md)

Use `ergora workflow plumbing run` for a single frozen graph or `ergora run start` for checkpointed execution. Each admitted tool uses its original operation ID. An unconfirmed outcome requires reconciliation against that operation before further execution.

The Task Contract binds decisions to the original evidence, required work units, successors and resource releases. The graph launch fence checks STOP, revocation, expiry and pause. A signed GitHub Actions notice can prompt readback of the selected job. Terminal acceptance still requires its original evidence.

Local rounds resume from committed checkpoints without a scheduling service. Online verification of original receipts requires the optional SDK and access to the original service.

Use `ergora workflow plumbing graph receipts PROJECT ID --online` to authenticate the original run and read its history. `ergora workflow plumbing graph recheck-notice PROJECT ID PAYLOAD --signature SIGNATURE` checks the signed source and rereads the selected job within its original grant.

[Configure bounded rounds](../training/controllers.md) · [Original campaign operator guide](https://github.com/inferiorMouse/Ergora/blob/24188dbd/docs/improvement/campaigns.md)
