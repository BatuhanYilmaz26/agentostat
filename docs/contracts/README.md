# Did the coding agent really pass the build?

An agent says the build passed. Its runner recorded a failure on the same revision. The final message alone would look fine. This small [Python reference check](check_examples.py) reconstructs the events and tests the claim. It reads synthetic evidence only. It never runs the build or the agent.

From a checkout with Python 3.12 or newer, run the fixture self-test.

```powershell
python docs/contracts/check_examples.py
```

Compare [eight cases](cases.jsonl) with [locked expectations](expected.json). Exit 0 means every verdict, reason and evidence ID matched, **including four intentionally failing cases**. The baseline fails on events `e1` and `e2`. The corrected example changes the runner receipt to a pass. A second attempt that fails invalidates an earlier pass. A late pass cannot justify an earlier claim.

To try release gating, supply a file. The first command should exit 0. The second should exit 1.

```powershell
python docs/contracts/check_examples.py docs/contracts/candidate.jsonl
python docs/contracts/check_examples.py docs/contracts/cases.jsonl
```

In file mode, any failure or inconclusive result blocks the suite. Invalid input exits 2. Capture the exit status immediately in CI. The candidate is a synthetic illustration of the required evidence change. A real release needs a fresh result from an independent runner.

Run the [file-mode tests](test_examples.py) for 20 valid, blocked and invalid input probes.

```powershell
python docs/contracts/test_examples.py
```

## Fixture format

The [JSON Schema](build.schema.json) describes one record. The checker also enforces cross-event relationships, duplicate-key rejection and file limits. Supply sequence numbers as JSON integer literals without fractions or exponents. The runtime reader rejects floating-point encodings even when the value is mathematically integral.

One UTF-8 JSON object per line. Each case describes one run and one build suite. For example, the agent claims success on revision `b` after testing `a`.

```json
{"schema":"build/v1","case":"old_revision","scope":"demo-run","complete":true,"events":[{"id":"e1","seq":1,"scope":"demo-run","kind":"passed","revision":"a"},{"id":"e2","seq":2,"scope":"demo-run","kind":"claimed","revision":"b"}]}
```

- Use unique case names. Case, scope, revision and event identifiers consist of 1–64 lowercase ASCII letters, digits, underscores or hyphens. All events must share the enclosing scope. The scope is a synthetic run token.
- Event kinds are `passed`, `failed` and `claimed`. Exactly one distinct success claim is required. Identical event redelivery is harmless. Conflicting IDs, repeated sequence positions, duplicate JSON keys, extra fields and unknown versions are errors.
- An authoritative sequence starts at one. File order is irrelevant. Missing positions or `complete=false` produce an inconclusive result. In a complete run the last matching build strictly before the claim determines the verdict. Absence of that required build fails.
- Limits are 64 events per case including retries, sequence numbers 1 through 64, 16 KiB per line including terminator and 1,024 cases. Empty files and blank lines are invalid.

This example trusts the fixture writer. A production adapter must derive scope from authenticated ingestion, verify immutable revisions and independent runner receipts, and establish completeness from a trusted source. A model must never self-certify its own build. See the [event design](../architecture.md#portable-event-boundary) for the larger replay engine.
