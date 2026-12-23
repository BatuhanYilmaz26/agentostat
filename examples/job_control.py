"""Operations for a dedicated synthetic Temporal namespace."""

import argparse
import asyncio
import json
import os
import re
from pathlib import Path

from temporalio.client import Client
from temporalio.service import TLSConfig

from examples.quality_jobs import (
    Job,
    LocalActivities,
    SchedulePermit,
    bounded_schedule,
    stop_schedule,
    worker,
)
from examples.stack_check import address
from quality_engine.schemas.replay import reject_duplicate_keys


def tls_config(endpoint: str) -> TLSConfig | bool:
    if endpoint == "127.0.0.1:7233" or (
        os.getenv("AGENTOSTAT_LOCAL_STACK") == "1" and endpoint == address(7233)
    ):
        return False
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]+:[0-9]{1,5}", endpoint):
        raise ValueError("Invalid host")
    return TLSConfig(
        client_cert=Path(os.environ["TEMPORAL_CERT_FILE"]).read_bytes(),
        client_private_key=Path(os.environ["TEMPORAL_KEY_FILE"]).read_bytes(),
        server_root_ca_cert=Path(os.environ["TEMPORAL_CA_FILE"]).read_bytes(),
    )


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["stage", "worker", "resume", "stop", "status"])
    parser.add_argument("name")
    parser.add_argument("--job", type=Path)
    parser.add_argument("--approve")
    parser.add_argument("--minutes", default=60, type=int)
    parser.add_argument("--runs", default=1, type=int)
    args = parser.parse_args()
    if not re.fullmatch("[a-z][a-z0-9-]{0,40}", args.name):
        parser.error("Use a short lowercase schedule name")
    endpoint = os.environ["TEMPORAL_ENDPOINT"]
    namespace = os.environ["TEMPORAL_NAMESPACE"]
    queue = "agentostat-" + args.name
    parts = os.environ["AGENTOSTAT_PARTITION"].split("/")
    if len(parts) != 3 or any(not re.fullmatch("[a-z0-9_-]{1,64}", s) for s in parts):
        parser.error("Require tenant/project/environment")
    root = await asyncio.to_thread(Path(os.environ["AGENTOSTAT_JOB_DIR"]).resolve, strict=True)
    permit = SchedulePermit(root, (parts[0], parts[1], parts[2]), endpoint, namespace, queue)
    if args.command == "stop":
        await asyncio.to_thread(permit.revoke)
    tls = tls_config(endpoint)
    async with asyncio.timeout(30):
        client = await Client.connect(endpoint, namespace=namespace, tls=tls)
    if args.command == "worker":
        actions = LocalActivities(root, permit.partition, require_expiry=True, permit=permit)
        await worker(client, queue, actions).run()
        return
    async with asyncio.timeout(30):
        if args.command == "stage":
            if not args.job:
                parser.error("--job required")
            raw = await asyncio.to_thread(args.job.read_bytes)
            job = Job(**json.loads(raw, object_pairs_hook=reject_duplicate_keys))
            await asyncio.to_thread(permit.stage, job, args.minutes, args.runs)
            await client.create_schedule(
                queue, bounded_schedule(job, queue, queue, args.minutes, args.runs)
            )
        handle = client.get_schedule_handle(queue)
        if args.command == "resume":
            if not args.approve:
                parser.error("--approve requires the staged schedule digest")
            await asyncio.to_thread(permit.approve, args.approve)
            try:
                await handle.unpause()
            except BaseException:
                await asyncio.to_thread(permit.revoke)
                raise
        elif args.command == "stop":
            await stop_schedule(client, handle)
        info = await handle.describe()
        digest, state, remaining, completed = await asyncio.to_thread(permit.status)
        print(
            json.dumps(
                dict(
                    approval_digest=digest,
                    approval_state=state,
                    local_remaining=remaining,
                    committed=completed,
                    paused=info.schedule.state.paused,
                    remaining=info.schedule.state.remaining_actions,
                    running=len(info.info.running_actions),
                    started=info.info.num_actions,
                    overlap_skips=info.info.num_actions_skipped_overlap,
                )
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
