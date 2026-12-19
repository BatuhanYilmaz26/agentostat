# Agentostat changes

## Unreleased · 0.1.0 development line

The repository is available under [MIT](LICENSE). No package index publication is implied. See the [verification ledger](docs/verification.md) for what has run.

### Replay and evaluation

- Grader replay-engine/0.1.3 adds synthetic invoice field checks and delegation scope checks to replay/v1. Recompute both sides of any comparison using the same grader. Older readers must be upgraded before sending the new event kinds.
- The [walkthrough](examples/acceptance.py) writes local reports for synthetic failures, corrections, transfer search, calibration and retrieval. The baseline intentionally blocks. The last step produces a draft only.
- Harvesting now requires a selected review, known matching revisions, a digest-shaped diagnosis and synthetic evidence. Use the optional partition ledger for durable duplicate detection. Replace split aliases and repeated queries before evaluation.

### Private operation

- Review services enforce scoped access and store blind ballots, stage receipts and deletion events. Use the [restore drill](docs/server.md#restore-an-older-backup-without-resurrecting-erased-reviews) before returning a recovered database to service. Refresh reporting projections before activating notification delivery.
- A [local archive migration](docs/production.md#synthetic-archive-retention) adds optional deadlines. Stop old writers before upgrading. Existing synthetic rows have no automatic expiry.
- The [synthetic host](docs/production.md#synthetic-host-recovery) requires paired stores and explicit partitions. Reconcile any earlier fixtures separately before starting a new directory.
- Bounded workers recheck expiry and cancellation before saving. Metrics require a separate credential. No public ingress or vendor account is created.

### Compatibility

| Surface | Evidence and limits |
| --- | --- |
| Python | Declared minimum 3.12. Standalone checks at the minimum. Full test suite and temporary wheel installation on Windows CPython 3.14 |
| CI on Linux | Standard-library evidence checks, deployment contracts, distribution boundaries and syntax checks. No full installed runtime test |
| Server extra | Signed access, PostgreSQL and metrics tested locally. Recheck the locked dependency graph before deployment |
| Optional labs | Synthetic data only. Keep the affected CX dependencies isolated. See [security guidance](SECURITY.md) |
| External adapters | Review each [integration](docs/enterprise-integrations.md) for its measured coverage before adoption |
