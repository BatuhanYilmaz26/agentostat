# Regional deployment

The [renderer](../examples/deployment.py) emits a Kubernetes List as JSON. It never authenticates, applies manifests or contacts an API server. Use the same recipe on EKS, GKE or AKS only after validating their respective workload, network and database controls. The defaults are small pilot limits. Offline CLI users need no cluster.

## Prerequisites

- Choose an approved private region and namespace named agentostat-REGION with [restricted pod admission](https://kubernetes.io/docs/concepts/security/pod-security-standards/), encrypted node traffic, network policy enforcement, resource quotas, at least two eligible nodes and a working resource metrics API. Confirm the DNS pod selector and the network plugin's IP handling. Check the combined effect of all namespace policies.
- Use a reviewed, signed Linux image by immutable registry digest containing Python on PATH, the verified wheel and its locked server dependencies in the system environment. No lab stack or credentials. Verify the image SBOM, signatures, source revision and CLI imports. Enforce image admission separately. A digest alone establishes no trust.
- For each service supply a read-only Secret named agentostat-replay-policy or agentostat-review-policy with key policy.json following the [identity contract](server.md). Mount the directory to allow refresh. For review also supply agentostat-review-database with key url containing the runtime DSN with verified TLS, never migration rights. Run the initial schema migration separately before deploying review.
- Provide private gateway pods labelled app.kubernetes.io/name=private-gateway in namespace agentostat-ingress. Restrict label and namespace changes to administrators. Enforce authentication, limits, TLS at ingress and encrypted transport to pods. No public Service or ingress is created. No service-account token is mounted.
- Replay and MCP require zero egress. Review permits PostgreSQL on one RFC1918 IPv4 address and cluster DNS. Validate that the approved DNS name resolves to the intended private IP. Plan IP rotation with the DB operator. Gateway authorization, DNS, registry, secrets and certificates are external prerequisites.

## Render and validate

Use the approved image reference and private DB address in the environment. The region below is illustrative. Review the output and the current kube context before a server-side dry run in an authorized test cluster.

```powershell
$region = "us-west-2"
New-Item -ItemType Directory -Force artifacts
python -I examples/deployment.py replay $region $env:REVIEWED_IMAGE | Set-Content -Encoding ascii artifacts/replay.json
python -I examples/deployment.py review $region $env:REVIEWED_IMAGE --db-ip $env:PRIVATE_DB_IP | Set-Content -Encoding ascii artifacts/review.json
python -I tests/unit/test_deployment.py
kubectl config current-context
kubectl apply --dry-run=server -f artifacts/replay.json
kubectl apply --dry-run=server -f artifacts/review.json
```

[Readiness](https://kubernetes.io/docs/concepts/workloads/pods/probes/) checks for a usable regional grant, public keys and unexpired policy. Review additionally checks all three row policies on a pooled connection. Liveness stays independent of database and issuer outages. Exclude both health paths from public routing. Set alerts for denied requests, 429/503 rates, saturation, policy lifetime, replication lag and export backlog.

## Private MCP resource

Use a distinct agentostat-mcp-policy Secret and separate audience. Supply the reviewed HTTPS endpoint in MCP_RESOURCE, with path /mcp and no query. This rendering assumes the default HTTPS port and a non-browser client. Route the endpoint and public resource metadata through the approved private gateway as described in the [MCP guide](api-reference.md#mcp-replay-resource). Keep health and metrics private. Use agentostat-mcp-metrics for the optional scraper token. Changing issuer or audience makes the running pods unready until their original policy is restored or a matching deployment starts.

```powershell
python -I examples/deployment.py mcp $region $env:REVIEWED_IMAGE --mcp-resource $env:MCP_RESOURCE | Set-Content -Encoding ascii artifacts/mcp.json
```

Check the output for the expected audience, no database credential and zero egress. Before deploying, exercise discovery, a scoped replay, a rejected origin and revocation through the target gateway.

## Rollout and reversal

After dry-run acceptance and change approval, deploy one service at a time through the release controller. Watch [Deployment rollout](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/) and pod events. Require two ready replicas and intentional denials for bad region, wrong subject, expired tokens and cross-tenant access. Exercise a synthetic replay, duplicate review, erasure and export reconciliation. Verify denied egress and logs without request bodies. Burst-test the gateway quota across replicas. CPU autoscaling is bounded to two through four replicas, with one additional rollout pod possible. Reserve at least 20 database connections for the default four-slot review pool during rollout, plus separate operational headroom.

Pause on regression. Restore the previous reviewed image and compatible policy through the controller, wait for readiness and repeat the same probes. Keep schema changes backward compatible through the rollback window. Rolling a Deployment back does not revert Secret values, database changes or external writes. Reapply deletions from the independent journal before a restored database serves reads. Record revision, operator, timestamps, failure rates, recovery time and outstanding reconciliation. Remove temporary grants after the drill.

## Observe the services

Pass `--metrics` to the renderer only after creating the corresponding agentostat-replay-metrics or agentostat-review-metrics [Secret](https://kubernetes.io/docs/concepts/configuration/secret/) with a token key. Each service needs its own credential. The generated pod mounts the directory read-only without subPath. Verify all replicas have observed a rotation before relying on the new credential. Configure the gateway to permit only an authorized scraper to reach the metrics route. This switch leaves the [network policy](https://kubernetes.io/docs/concepts/services-networking/network-policies/) unchanged.

Outside Kubernetes, set AGENTOSTAT_METRICS_TOKEN_FILE to a read-only secret file to enable GET /metrics. Use a distinct random bearer credential of 32–256 URL-safe alphanumeric, dash or underscore characters. Replace the file atomically and reload the scraper credential during rotation. The endpoint is absent by default. Keep it on a separate private TLS scrape route, deny external forwarding and allowlist only the authorized scraper. The reference NetworkPolicy only allows the private gateway. Grant an additional scraper path deliberately if required.

Configure [Prometheus text scraping](https://prometheus.io/docs/instrumenting/exposition_formats/) with authorization type Bearer and credentials_file, a separate per-pod target for each process, and job names agentostat-replay and agentostat-review. Keep one server process per container. Set region and deployment labels at discovery. Do not include an identity, query, URL or payload in labels. Import the [Grafana dashboard](../configs/agentostat-dashboard.json) using the [dashboard importer](https://grafana.com/docs/grafana/latest/visualizations/dashboards/build-dashboards/import-dashboards/). Choose your Prometheus data source. No external dashboard service is required for application operation.

The request histogram measures ASGI time including streamed request reads for /v1/ paths and /mcp. It excludes health and scrape traffic and cannot observe work rejected by the ingress or Uvicorn before ASGI. Track those layers separately. Counters reset on process restart. A successful HTTP exchange can contain a failed replay check. Follow both panels.

| Signal | Operator response |
| --- | --- |
| Missing scrape or readiness failure | Check target discovery, private ACL, file mounts, current grant expiry and database policies before returning pods to traffic |
| Rising limited responses | Compare gateway limits and per-replica in-flight work. Reduce replay fan-out before scaling DB pools |
| Timeouts or high p95 | Check regional dependencies, DB pool saturation and input sizes. Preserve a blocked decision on unavailable evidence |
| Repeated denies after rotation | Verify issuer, audience, deployment time and revocation propagation. Never log the token |
| Rising inconclusive checks | Reconcile source counts and sequence positions before interpreting regressions |

Define thresholds from the deployment's own measured baseline and error budget. The dashboard aggregates short windows via [rates and histogram quantiles](https://prometheus.io/docs/prometheus/latest/querying/functions/).
