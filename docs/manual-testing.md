# Manual testing guide

This guide walks through every locally verifiable capability in Agentostat without paid credentials or cloud accounts. Run all commands from the repository root.

## 0. Ambient agent

Play the three stories, then look at the files the demo changed in the folder it prints.

```powershell
uv run --offline --no-sync agentostat demo
```

Expected: exit `0`. The output limit rises without a person, the prompt edit is applied after an approval, a harmful change is undone, and the last line reports an intact decision log.

To try it live, follow [watch your own application](ambient.md#watch-your-own-application). Send a few runs that contain a problem, open the console link and check that the incident, its evidence and the proposed diff match what you sent.

## 1. Zero-dependency build-evidence check (Python 3.12+)

Uses only the Python standard library to demonstrate a false build-success claim, revision mismatch, and truncated run handling:

```powershell
python docs/contracts/check_examples.py
python docs/contracts/test_examples.py
```

Expected: `check_examples.py` prints eight fixture verdicts (baseline fails with `build_failed`, corrected passes with `build_passed`, missing/truncated return `inconclusive`) and exits `0`; `test_examples.py` passes `OK`.

## 2. Full offline acceptance walkthrough

Runs the end-to-end synthetic pipeline in one command: failure detection, reproduction, 5-layer RCA diagnosis, incident tracking, evidence-first RAG synthesis, ToolGrad transfer search, statistical uncertainty & threshold selection, GEPA vs. simple search, authenticated MCP delegation narrowing, and approval → shadow → canary → rollback simulation.

```powershell
uv run --offline --no-sync python -m examples.acceptance
```

Inspect the printed `artifacts/acceptance-*/results/` folder:
- `comparison.md` — human-readable baseline (`fail`) → candidate (`pass`) CI comparison.
- `baseline.xml` / `candidate.xml` — JUnit XML reports for CI systems.
- `workloads.json` — synthetic invoice extraction and delegation scope fixes (`fixed: 2`).
- `transfers.json` — bounded ToolGrad-inspired transfer search & clean-state confirmation.
- `evidence/draft.json` — reproduction receipt, 5-layer diagnosis anchor, and draft proposal.
- `summary.json` — complete summary including `rag_synthesis`, `statistics`, `incidents`, `mcp_delegation`, `rollout_simulation`, and SHA-256 digests of every emitted file.

## 3. Portable JSONL, OTLP JSON, and TypeScript parity

Verify that Python OTLP projection and TypeScript JSONL emit identical evidence verdicts:

```powershell
New-Item -ItemType Directory -Force artifacts\parity | Out-Null
uv run --offline --no-sync python -m examples.plain_python_replay --otel | Set-Content -Encoding ascii artifacts\parity\spans.json
uv run --offline --no-sync python -m quality_engine.replay.cli import-otel artifacts\parity\spans.json --output artifacts\parity\py.jsonl
uv run --offline --no-sync python -m quality_engine.replay.cli replay artifacts\parity\py.jsonl --output artifacts\parity\py.json
node examples/producer.ts | Set-Content -Encoding ascii artifacts\parity\ts.jsonl
uv run --offline --no-sync python -m quality_engine.replay.cli replay artifacts\parity\ts.jsonl --output artifacts\parity\ts.json
uv run --offline --no-sync python -m quality_engine.replay.cli compare artifacts\parity\py.json artifacts\parity\ts.json --markdown artifacts\parity\diff.md
```

Expected: exit code `0` and `unchanged_pass` across both producers.

## 4. Reproducible wheel build and clean offline install check

Verify clean wheel and sdist generation, byte-identical sdist rebuild, CycloneDX server SBOM (no `orjson` or lab packages), and isolated offline installation of the generated `agentostat` CLI:

```powershell
$target = "dist/manual-" + (git rev-parse --short=12 HEAD)
uv run --offline --no-sync --with hatchling==1.33.0 python tests/release_check.py $target --install-check
```

Expected: `Installed wheel imports and CLI exits 1, 0, 2 verified` plus a JSON manifest containing SHA-256 hashes for the `.whl`, `.tar.gz`, and `sbom.cdx.json`.

## 5. Full local quality gate (lint, strict typing, unit suite, audits)

```powershell
uv run --offline --no-sync ruff format --check src examples tests docs/contracts
uv run --offline --no-sync ruff check src examples tests docs/contracts
uv run --offline --no-sync mypy src examples tests docs/contracts
uv run --offline --no-sync mypy --python-version 3.14 src examples tests docs/contracts
uv run --offline --no-sync python -m pytest -q
uv run --offline --no-sync python tests/check_distribution.py
uv run --offline --no-sync python tests/check_public.py
uv audit --frozen --no-build --no-group cx-lab --no-group checks --no-group rag-lab --no-group evaluation-lab
```

Expected: zero formatting/lint/mypy errors, all offline unit tests passing, and zero vulnerabilities in the 41-package server dependency graph.

## 6. Optional local Docker integration stack

Run the [stack harness](../examples/stack_check.py) with the checkout dependencies and the five Compose images already cached. It uses a fresh project name, an empty Compose environment file and [port overrides](https://docs.docker.com/reference/compose-file/merge/#replace-value) to isolate PostgreSQL, Phoenix, the collector, LiteLLM and Temporal. Each service has a Docker-assigned loopback port. Other projects may keep the default ports. The harness disables image pulls and builds, checks the actual mappings, enables the restore drill and removes its own containers and volumes on exit.

```powershell
uv run --offline --no-sync python -m examples.stack_check --full --load
```

Omit --full to run the integration suite alone. Add --load for the three synthetic burst checks. The integration suite exercises database isolation, blind ballots, deletion recovery, collector redaction, worker loss, schedule approval and cancellation. The harness prints its unique project name before startup. After a forced process exit, inspect that exact project's containers and volumes before cleaning up. Avoid pointing tests at a shared database.

## 7. Optional cloud sandbox qualification

See [cloud-sandbox.md](cloud-sandbox.md) for least-privilege AWS Bedrock, Google Vertex AI, and Azure Foundry one-shot preflight and cost-bounded verification procedures.

## Release verification and promotion

In the [manual workflow](../.github/workflows/release.yml), choose **verify** and specify the tag corresponding to the package version (currently v0.1.0). This mode checks the dispatch revision, rebuilds the wheel from the source distribution, compares bytes and verifies the installed command across supported Python versions. It does not publish. The build records the source commit, version, SHA-256 values and CycloneDX dependency inventory. Only the two files in the packages directory are eligible for registry upload.

For an authorized release, confirm project ownership and configure [Trusted Publishing](https://packaging.python.org/en/latest/guides/publishing-package-distribution-releases-using-github-actions-ci-cd-workflows/) separately for both indexes and the corresponding protected GitHub environments. Require independent reviewers, restrict deployments to the release tags and prevent tag updates or deletion. The workflow checks the [protected ref flag](https://docs.github.com/en/actions/reference/workflows-and-actions/variables) and tag name. Review the actual rules as well.

1. Dispatch **testpypi** from the protected version tag after reviewing the verified commit. Review the attestation, manifest and post-upload confirmation before continuing.
2. Dispatch **pypi** from the same tag. The workflow checks [index metadata](https://docs.pypi.org/api/json/) and downloads both TestPyPI archives to verify exact bytes before production approval. A changed build, additional file, missing file or yanked release blocks this step.
3. Check both downloads again in the production confirmation job. If a post-upload check fails, treat the upload as potentially public, inspect the index and follow the incident process. Never overwrite an existing version or silently bypass a failed comparison.
