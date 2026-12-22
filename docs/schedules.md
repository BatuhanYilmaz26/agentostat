# Bounded synthetic jobs

The [operator CLI](../examples/job_control.py) stages paused [Temporal schedules](https://python.temporal.io/temporalio.client.ScheduleState.html). Use a dedicated namespace and one worker directory and queue per partition. Only trusted operators should have permission to change schedules or start workflows. The synthetic worker has no model or business credentials. Its SQLite store requires persistent local storage. Do not share that store across hosts.

Use the existing checkout environment and an isolated Temporal service. These commands create a fresh synthetic directory and a paused schedule with one permitted scheduled run. The digest is computed over parsed cases, independent of JSON whitespace. Give each trial a distinct name.

```powershell
$env:TEMPORAL_ENDPOINT = "127.0.0.1:7233"
$env:TEMPORAL_NAMESPACE = "default"
$env:AGENTOSTAT_PARTITION = "legacy/build/fixture"
$name = "audit-" + [guid]::NewGuid().ToString("N")
$env:AGENTOSTAT_JOB_DIR = (New-Item -ItemType Directory -Path "artifacts/$name").FullName
$digest = "ee277e6ca9004e38d6c194af7549f44f3f2501c62d3dc84dc986215dd590a527"
Copy-Item docs/contracts/candidate.jsonl "$env:AGENTOSTAT_JOB_DIR/$digest.jsonl"
$job = @{mode="review"; source=$digest; budget=1; expires=[DateTimeOffset]::UtcNow.AddMinutes(15).ToUnixTimeSeconds()}
$job | ConvertTo-Json | Set-Content -Encoding ascii "$env:AGENTOSTAT_JOB_DIR/job.json"
uv run --offline --no-sync python -m examples.job_control stage $name --job "$env:AGENTOSTAT_JOB_DIR/job.json" --minutes 2 --runs 1
uv run --offline --no-sync python -m examples.job_control worker $name
```

In a separate shell set the same endpoint, namespace, name, AGENTOSTAT_PARTITION and AGENTOSTAT_JOB_DIR. Review the exact job, schedule interval, maximum runs, expiry and target from staging. Supply its approval_digest on resume. Confirm the paused state before resuming. Use stop to pause future starts and request cancellation of reported active runs. Recheck status and reconcile the worker output before removing the schedule in Temporal.

```powershell
uv run --offline --no-sync python -m examples.job_control status $name
uv run --offline --no-sync python -m examples.job_control resume $name --approve REVIEWED_DIGEST
uv run --offline --no-sync python -m examples.job_control stop $name
```

The controller and worker must share the same private directory. Staging binds the approval digest to the job, partition, endpoint, namespace, queue, interval and run limit. Status reports the controller state, remaining worker admissions and number of committed results separately from Temporal schedule counters. A new workflow execution consumes an admission before reading inputs. An activity retry under the same workflow run ID reuses the admission. A failed or cancelled run keeps its slot. Report digests commit with the corresponding execution identity.

Stop revokes local admission before contacting Temporal. A failed resume also attempts revocation. Check both systems after any interruption. A stopped schedule cannot be reapproved. Stage a fresh name for a new approval. Protect the directory from modification and restrict schedule editing, direct workflow starts and manual triggers. The controller trusts its local operator. The digest does not authenticate a person or independently enforce the server's trigger times.

The [worker](../examples/quality_jobs.py) accepts review, synthesis (one case and budget ≥6) and candidate (second digest in candidate, budget covers both suites). The worker checks expiry in Unix seconds at entry, after obtaining the write lock and immediately before commit. Activity heartbeats deliver cancellation to the worker. Cancellation observed by either write check rolls back the transaction. A late cancellation or timeout can still race with commit. Check the stored digest before retrying. Identical outputs deduplicate by digest. A [skip policy](https://python.temporal.io/temporalio.client.SchedulePolicy.html) limits overlaps and pauses on failure. Manual triggers and backfills require separate administrative controls. An expiry bounds a scheduled job and carries no business authority.

For any other endpoint use host:port and supply read-only TEMPORAL_CERT_FILE, TEMPORAL_KEY_FILE and TEMPORAL_CA_FILE paths for mTLS. Grant the worker only its namespace and required operations. Rotate certificates using replacement workers, then drain old workers. Test history replay against retained histories before an upgrade. Only loopback has been exercised.
