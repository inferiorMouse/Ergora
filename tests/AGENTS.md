# Test change entry point

Before adding, adjusting, or deleting tests, read the [scripts and checks protocol](../docs/architecture/component-change-protocols.md#scripts-and-checks), then find existing fixtures and actual state transitions for the behavior. Tests protect against reachable risks, and expected relationships come from valid configuration; record original failures separately from runs after corrections.

Update explicit CI groups only when a new test file has an independent necessity. Pure documentation changes add no tests; removing duplicate tests requires explaining which seam now covers their unique risks. Label source, installation, service substitutes, actual external calls, and business acceptance separately.

Extend one incident into a named case at the cheapest real caller. Keep the original inputs, share readable builders and contract-checked fakes, and prove the intended failure with an independent oracle. Reuse the same contract across peers.

Follow the [testing guide](../docs/architecture/testing.md) for protected risks and isolation. The temporary `architecture/test_hygiene_baseline.json` only declines. Reduce counts or delete entries with each cleanup. Never add entries or raise counts.
