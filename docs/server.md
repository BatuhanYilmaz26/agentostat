# Private replay service

See [regional deployment](deployment.md) for private cluster resources, readiness and rollback checks.

The optional server group supplies [PyJWT](https://pyjwt.readthedocs.io/en/stable/api.html), cryptography and asyncpg. The offline CLI requires no identity service. Use the existing locked server environment behind an authenticated private TLS ingress. Strip forwarded identity and duplicate authorization headers, reject cleartext traffic, disable request logging, enforce fleet-wide quotas and protect against slow clients. No bearer credentials in URLs.

## Identity contract

An administrator mounts a read-only JSON policy file and replaces it atomically during rotation. Protect its integrity like a deployment manifest. The issuer alone holds the private key. Replace example values including the expired timestamp. Use escaped newlines in the PEM string.

```json
{
  "issuer": "https://issuer.example",
  "audience": "agentostat",
  "expires": 1,
  "public_keys": {"key01": "REPLACE_WITH_RSA_PUBLIC_KEY_PEM"},
  "revoked": [],
  "grants": [
    {"subject":"operator","client":"cli","tenant":"demo","project":"local",
     "environment":"test","region":"local","capabilities":["replay"]}
  ]
}
```

[Access verification](../src/quality_engine/identity.py) uses a restricted [JWT access token](https://www.rfc-editor.org/rfc/rfc9068.html) profile. Require exactly typ at+jwt, alg RS256, kid from this map, RSA ≥2048 bits and one exact audience. Require iss, aud, sub, client_id, jti, integer iat ≤ nbf < exp, lifetime ≤900 seconds and space-separated scope. Issue `agentostat.replay` to an explicitly mapped subject and client pair. Each pair resolves to one partition. Reject ambiguous grants. The service intersects token scopes with local permissions. Never grant a shared subject to independent reviewers.

Overlap old and new public keys through the maximum token lifetime unless compromised. Remove compromised keys immediately. Add revoked jti strings to revoked through expiry. Roll out the new file to every replica, verify denials on each and refresh the policy before its own Unix expiry. Unreadable or invalid policy denies access. Keep clocks synchronized.

## Start and verify

```powershell
$env:AGENTOSTAT_REGION = "local"
$env:AGENTOSTAT_POLICY_FILE = (Resolve-Path secrets/policy.json).Path
uv run --offline --no-sync python -m uvicorn quality_engine.identity:app --factory --host 127.0.0.1 --port 8010 --no-access-log --no-proxy-headers
```

POST one application/json [envelope](../examples/plain_python_replay.py) to `/v1/replay` using an Authorization bearer header. A valid transport response may still report a failed check. The default process admits four concurrent requests and 60 requests per subject/client per fixed minute. Restart resets these counters. Use the [test suite](../tests/unit/test_identity.py) to exercise temporary keys over loopback, denial, rotation and mid-request revocation without a real issuer. No automatic discovery or remote key fetching.

## Durable review

Run [the review service](../src/quality_engine/review_server.py) separately with the same identity contract. Provision a private PostgreSQL database per approved region. Use a dedicated migration identity and a separate unprivileged login with CONNECT, no schema CREATE, no role memberships, no elevated attributes and no owner rights. Revoke public schema creation. Restrict connectivity to the service. Require verified TLS and inject URLs via a secret manager. Never use Compose credentials outside a disposable test.

1. In a one-time migration job set AGENTOSTAT_MIGRATOR_URL and AGENTOSTAT_RUNTIME_ROLE (the unprivileged login name). Run `python -m quality_engine.review_server`. This creates schema agentostat in one transaction. Repeating against an existing schema fails closed. Keep migration access away from the runtime.
2. In a separate workload set AGENTOSTAT_DATABASE_URL to the runtime DSN, AGENTOSTAT_REGION and AGENTOSTAT_POLICY_FILE. Use one fixed issuer per database and stable subject IDs. Check the effective privileges before startup. Every pooled connection verifies forced row security and rejects elevated identities. A custom PostgreSQL setting carries the authenticated boundary inside each transaction. This contains omitted SQL predicates. A party with database credentials can set that variable directly, so never expose SQL to tenants.
3. Start the server with the command below. Assign each action to its own client with the matching capability and token scope, e.g. review and agentostat.review. Keep reviewer grants separate from reading, submission and administration.

```powershell
uv run --offline --no-sync python -m uvicorn quality_engine.review_server:app --factory --host 127.0.0.1 --port 8011 --no-access-log --no-proxy-headers
```

All endpoints take POST application/json. Send the original sanitized case with opaque IDs. Store the returned digest and item ID at the host. A host should give each reviewer the same evidence through its own access-controlled UI.

| Path | Request | Result |
| --- | --- | --- |
| /v1/submit | One replay envelope | Same run and digest deduplicate. Changed data returns 409 |
| /v1/review | envelope, digest and marks keyed by all [nine criteria](../src/quality_engine/review.py). Each mark contains an event_id and boolean passed | Two distinct non-submitter subjects. No reviewer identities or prior votes in the response. A changed vote returns 409 |
| /v1/read | run_id and digest | Pending until two ballots. Disagreements remain disputed. Replay failures still count |
| /v1/erase | run_id and digest | Clears state including ballots. Keeps a scoped tombstone that blocks reingestion |
| /v1/export | after as integer, initially 0 | Up to 100 ordered changes with position, item, action and created time |

For a complete request sequence see the [database test](../tests/integration/test_review_server.py). The online service reviews all admitted submissions. Use the offline sampler for population estimates. The service never approves a business effect.

Writers serialize per partition. The change feed and review state commit together. Consumers must deduplicate by partition and position, process erasures and persist the last applied position atomically with the downstream update. Gaps are normal. On ambiguous failure retry identical requests. Reconcile all source IDs at the host. Keep a separate retention policy for the restricted pseudonymous audit log, backups and feed consumers. The database never stores the supplied transcript. Event IDs, subject digests and run digests can still be identifying. Erasure here cannot remove independent copies.

## Independent reporting database

Run the [reporting client](../src/quality_engine/projection.py) as a separate export-only identity. Set AGENTOSTAT_REVIEW_ORIGIN to the trusted HTTPS origin and inject AGENTOSTAT_EXPORT_TOKEN through the workload secret manager. Use one protected directory per region and partition. Avoid logging tokens or storing databases in the checkout.

```powershell
python -m quality_engine.projection reports.sqlite3 region/tenant/project/environment
```

Each invocation pulls at most 100 transitions, checks the boundary, page digest and source position, then commits the deduplication journal and counters in one SQLite transaction. Schedule one consumer per partition. Continue until the after cursor stops advancing. Compare the resulting position to the source head before treating counts as current. A failed or stale page requires reconciliation. Never reset a lagging source by dropping the consumer journal. A digest detects corruption. Server authentication depends on the configured origin and TLS.

Counts track lifecycle only. Reviewed means two votes were received, including disagreements. Erasing a review removes it from active totals and retains pseudonymous deduplication metadata. Protect this ledger independently from the primary database. The consumer does not delete copies held in other destinations.

## Release evidence

For an existing two-table deployment run the migration once with AGENTOSTAT_UPGRADE_ROLLOUTS=1 using the same schema owner and runtime role before upgrading application replicas. Fresh databases use the standard bootstrap. Take a backup first. The new table is append-only for the runtime role. Keep reports, candidate bytes and deployment control at the host.

Use separate nomination, human review and release subjects. Issue only their respective grants and token scopes. Bind each POST to a unique slot (lowercase opaque identifier) and three distinct digest strings named candidate, baseline and report. Use sha256 followed by a colon and 64 lowercase hex characters. Verify artifact bytes and report provenance at the host before submitting. Retain one immutable report per evaluation.

| Endpoint | Additional fields | Effect |
| --- | --- | --- |
| /v1/nominate | passed true, hard_failures 0 | CI records an eligible candidate. Slot reuse is rejected |
| /v1/approve | expires as Unix seconds | A different reviewer grants consent no longer than the current policy and token lifetime |
| /v1/advance | expected, measurement digest, healthy, hard_failures, exposure | A third subject records an evidence-backed transition from approved to shadow, shadow to canary or canary to evaluated |
| /v1/inspect | None | Returns the recorded stage, measurement references and current approval validity |
| /v1/rollback | None | Closes the slot and records the baseline to restore even after consent expires |

Set minimum_exposure in the mounted policy to the reviewed positive integer threshold. No advancement is possible without it, healthy true, zero hard failures and fresh measurement evidence at each stage. The initial measurement covers preflight evaluation. Subsequent measurements cover the preceding stage. Use [the database integration test](../tests/integration/test_review_server.py) for exact requests. Reinspect after any ambiguous response. Revoke a grant by removing the reviewer permission or revoking the approval token ID through expiry. Record rollback for permanent closure. Ensure the host independently stops traffic and restores the baseline.

This ledger records assertions from authenticated operators. It cannot verify a person's decisions, execute a canary, replace policy or route traffic. Treat incomplete measurements, missing approval and lost connectivity as release blockers.

## Restore an older backup without resurrecting erased reviews

Use the [recovery command](../src/quality_engine/recovery.py) only against a quarantined copy with all application clients disconnected. Protect the independent reporting database and its checkpoints separately from the primary database. Run the first command on the reporting host after verifying that its cursor matches the authoritative high-water mark. Archive the resulting checkpoint and through position in a trusted, access-controlled record outside both stores.

```powershell
python -m quality_engine.recovery reports.sqlite3 region/tenant/project/environment
```

On recovery, obtain that independently saved checkpoint. Never generate a new trusted value from the copy being checked. If there are later acknowledged deletions or the original reporting consumer had gaps, keep the restored database closed and recover from the primary transaction log. Inject AGENTOSTAT_RESTORE_URL for the isolated target with the unprivileged application login. Confirm the host address and database name independently. Run the dry check before applying.

```powershell
python -m quality_engine.recovery reports.sqlite3 region/tenant/project/environment --checkpoint $env:TRUSTED_CHECKPOINT --database isolated_restore
python -m quality_engine.recovery reports.sqlite3 region/tenant/project/environment --checkpoint $env:TRUSTED_CHECKPOINT --database isolated_restore --apply
```

For interleaved erasures on the same database, supply an independently authorized journal, partition and checkpoint for every additional partition in the restore inventory. The same file can contain several partition journals. For example, run this dry check before repeating the identical command with `--apply`.

```powershell
python -m quality_engine.recovery reports.sqlite3 region/tenant/project/environment --checkpoint $env:TRUSTED_CHECKPOINT --database isolated_restore --include second.sqlite3 region/second/project/environment $env:SECOND_CHECKPOINT
```

The command accepts up to 64 partitions and 100,000 journal events in total. It checks each history under its own row policy in one transaction, then replays missing deletions in database position order. A bad checkpoint, overlapping positions or a gap inside the deletion suffix stops the batch. The dry check cannot prove the identity sequence will generate the first expected position or that the inventory is complete. Repeat the dry check after applying and require zero outstanding deletions. Only a suffix of erasures with their original timestamps and matching generated positions is recoverable. An older projection missing timestamps, unexpected activity, divergence, sequence gaps or more than 100,000 events requires database-level recovery. PostgreSQL sequences can advance even after rollback. Discard a failed recovery copy and start from a fresh restore. Do not retry by changing sequence values.

Before opening traffic verify all partitions against an independent inventory, invalidate stale release grants, reconcile ballots, downstream exports and retention obligations, and repeat isolation tests. This procedure does not restore lost votes, reauthorize a release or erase backups held elsewhere.

## Private review notifications

The [notification adapter](../src/quality_engine/notifications.py) runs beside an authorized [projection](../src/quality_engine/projection.py). It has no destination, network sender or user interface. Keep one protected database per partition and private destination. Only ingest current pages fetched directly from the trusted regional service.

1. Pull all pages to the latest reported head. Refresh at least every minute. A missing, incomplete or stale local checkpoint blocks delivery and lookup. Local freshness measures the last accepted poll. Treat any feed outage as a reason to suspend dispatch.
2. Construct `queue = Notifications(projection)` and call `notice = queue.claim()`. An empty result means no work is eligible right now. Forward only `notice.message()` through the host's approved delivery path after rechecking current state. Bind the relative path to a fixed private console origin. Do not expose the lease or send traces, tenant names or tokens. Treat the opaque key as sensitive metadata.
3. Require the destination to deduplicate by the supplied key. Call `queue.acknowledge(notice)` only after a confirmed write. On a lost response, reconcile by key. Each lease lasts 30 seconds. A retry uses the same key with a different lease. Alert on `queue.exhausted()` and reconcile manually after three attempts. A crash after sending can still duplicate messages if the receiver ignores the key.
4. The host implements the /reviews page. Verify the signed user token and current grant at each lookup. Pass the resulting principal and fragment to `queue.resolve(principal, key)`. This returns only an item digest. Independently enforce assignment, current access and erasure against the authoritative system before exposing any evidence. The review endpoint still enforces the voting rules. A link grants no access. Keep fragments out of analytics and logs.

Delivery is opt-in. Pending items in a new projection include historical submissions. Review the backlog before attaching a real destination. A message already delivered cannot be recalled by a local erasure.
