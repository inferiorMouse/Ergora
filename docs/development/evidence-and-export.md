# Verify a portable handoff

English · [简体中文](../zh-CN/development/evidence-and-export.md) · [Documentation](../README.md)

## Collect and verify handoff packets offline

Obtain the original evidence ZIP from its owner and the expected SHA-256 through an independent channel. Inspect or verify the package offline:

```bash
ergora workflow plumbing handoff verify ./task-handoff.zip --sha256 EXPECTED_PACKET_SHA256
ergora workflow plumbing handoff read --help
```

Verification checks the original material, identities and receipts. Approval, execution and cleanup retain the outcome recorded by their owners. [Registered candidate checks](run-and-recover.md)
