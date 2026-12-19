# Check research sources

English · [简体中文](../zh-CN/improvement/research.md) · [Documentation](../README.md)

## Bounded source checks

The default research layer is `{"tool":"urls"}`. It accesses only explicitly specified HTTP(S) materials, saving original snapshot SHAs and sources and proposing a new candidate only when content changes. It checks source changes; it does not automatically write model research conclusions, execute web instructions, write active memory, or modify Skills.

```bash
ergora project research run my-project https://example.com/official-doc --id docs-check-r1 --max-bytes 1000000 --timeout 30
ergora project research list my-project
ergora project research show my-project docs-check-r1
ergora project research proposal my-project PROPOSAL_ID
ergora project research review my-project PROPOSAL_ID --status reviewed --revision 1 --reason 'Verified source and applicable version'
ergora project research cancel my-project docs-check-r1
```

Inputs freeze under the same ID; repeating a terminal invocation returns the original result without refetching. After process interruption, use the same ID and input to recover recorded sources, preserving cumulative byte and runtime budgets. Unprovable runtime after the last checkpoint is charged conservatively and may exhaust remaining time. Unconfirmed transfers retain their remaining byte allowance (`reserved_bytes`), and recovery fails visibly; to fetch again, explicitly create a new task with a new budget. Each task has 1–10 sources; bytes bound the total response bodies received for the entire task, and redirect bodies are closed immediately. Fetch failures, limits, timeouts, and cancellation retain status. DNS, headers, and body fetching use terminable Linux child processes that also terminate when the parent dies. After requesting cancellation, still inspect the confirmed actual terminal state. Reviewing materials does not adopt them automatically; save a summary you have confirmed through `ergora project memory save`, using the source URL and snapshot SHA as source/revision.

By default, DNS results are checked and private addresses rejected; redirects receive the same checks. Explicitly add `--allow-private` for trusted intranet materials. This is not a network sandbox or DNS-rebinding isolation; operators must trust sources and apply actual network policies. HTML previews are plain text without script execution; raw data is retained only as download / evidence files.
