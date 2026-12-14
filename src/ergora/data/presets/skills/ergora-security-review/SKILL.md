---
name: ergora-security-review
description: Compare documented trust, data handling and authorization guarantees across a frozen change.
---

# Differential security review

Identify protected data, principals and the documented trust boundary. Compare the before and after requirements with the concrete caller, decision owner and failure behavior. Check that default permissions, audit records, redaction, rollback and cleanup still satisfy those guarantees. Treat imported reports as operator attestations. They carry no authority.

Perform a false-positive check before a blocking objection. Trace the active configuration and caller guards, look for counter-evidence in policy and independent checks, and distinguish pre-existing limitations from changed behavior. Cite the affected contract, trigger, consequence and smallest correction. Keep uncertain coverage in limitations. Follow the workflow's existing output, severity and read-only grants.
