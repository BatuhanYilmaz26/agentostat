# Contributing to Agentostat

Start with a synthetic case that exposes the problem. For an ordinary defect use the [issue tracker](https://github.com/BatuhanYilmaz26/agentostat/issues). Include the commit, Python version, command, expected result and observed result. Follow the [security policy](SECURITY.md) for sensitive reports.

## Change a rule

1. Decide which evidence is authoritative. Document the event fields, scope, revision and ordering requirement. Distinguish invalid input from an inconclusive trace.
2. Add a passing control, a failing counterexample and incomplete evidence. Include duplicates, mixed scope or stale revisions where relevant. The [invoice and delegation example](tests/unit/test_business.py) demonstrates these cases.
3. Keep the check deterministic. Route it through [replay](src/quality_engine/replay/engine.py) and include only opaque evidence references in reports. Update the OTLP allowlist deliberately. Prevent new host dependencies from entering the core.
4. Update the [change log](CHANGELOG.md) and the [verification ledger](docs/verification.md) with the actual test boundary and remaining uncertainty.

## Before opening a pull request

Use a reviewed, locked environment following the [setup instructions](README.md). Run from the repository root.

```powershell
uv run --offline --no-sync ruff format --check src examples tests docs/contracts
uv run --offline --no-sync ruff check src examples tests docs/contracts
uv run --offline --no-sync mypy src examples tests docs/contracts
uv run --offline --no-sync mypy --python-version 3.14 src examples tests docs/contracts
uv run --offline --no-sync python -m pytest -q
uv run --offline --no-sync python -m examples.acceptance
```

The last command needs the evaluation and retrieval groups. Keep generated results local. Document skipped tests and any new dependency, its upstream source and review, the lockfile change and the reason it is needed. Avoid unrelated upgrades.

## Compatibility and review

The repository owner decides scope, compatibility and release approval. A merged change grants no authority to deploy, publish packages or contact a provider. Submit only material you can contribute under the project's [MIT license](LICENSE).

The distribution, event envelope, workload schemas and grader have separate versions. Pin a commit during the preview. Document breaking changes, give a migration example and retain a regression case for the old input. Introduce a new workload version for incompatible field changes. Recompute baseline and candidate reports using the same grader. Never silently reinterpret existing evidence or authorize an effect from a comparison.
