# Regional deployment

The [renderer](../examples/deployment.py) emits a Kubernetes List as JSON. It never authenticates, applies manifests or contacts an API server. Use the same recipe on EKS, GKE or AKS only after validating their respective workload, network and database controls. The defaults are small pilot limits. Offline CLI users need no cluster.

## Prerequisites

- Choose an approved private region and namespace named agentostat-REGION with [restricted pod admission](https://kubernetes.io/docs/concepts/security/pod-security-standards/), encrypted node traffic, network policy enforcement, resource quotas, at least two eligible nodes and a working resource metrics API. Confirm the DNS pod selector and the network plugin's IP handling. Check the combined effect of all namespace policies.
- Use a reviewed, signed Linux image by immutable registry digest containing Python on PATH, the verified wheel and its locked server dependencies in the system environment. No lab stack or credentials. Verify the image SBOM, signatures, source revision and CLI imports. Enforce image admission separately. A digest alone establishes no trust.
- For each service supply a read-only Secret named agentostat-replay-policy or agentostat-review-policy with key policy.json following the [identity contract](server.md). Mount the directory to allow refresh. For review also supply agentostat-review-database with key url containing the runtime DSN with verified TLS, never migration rights. Run the initial schema migration separately before deploying review.
- Provide private gateway pods labelled app.kubernetes.io/name=private-gateway in namespace agentostat-ingress. Restrict label and namespace changes to administrators. Enforce authentication, limits, TLS at ingress and encrypted transport to pods. No public Service or ingress is created. No service-account token is mounted.
- Replay requires zero egress. Review permits PostgreSQL on one RFC1918 IPv4 address and cluster DNS. Validate that the approved DNS name resolves to the intended private IP. Plan IP rotation with the DB operator. Gateway authorization, DNS, registry, secrets and certificates are external prerequisites.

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

## Rollout and reversal

After dry-run acceptance and change approval, deploy one service at a time through the release controller. Watch [Deployment rollout](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/) and pod events. Require two ready replicas and intentional denials for bad region, wrong subject, expired tokens and cross-tenant access. Exercise a synthetic replay, duplicate review, erasure and export reconciliation. Verify denied egress and logs without request bodies. Burst-test the gateway quota across replicas. CPU autoscaling is bounded to two through four replicas, with one additional rollout pod possible. Reserve at least 20 database connections for the default four-slot review pool during rollout, plus separate operational headroom.

Pause on regression. Restore the previous reviewed image and compatible policy through the controller, wait for readiness and repeat the same probes. Keep schema changes backward compatible through the rollback window. Rolling a Deployment back does not revert Secret values, database changes or external writes. Reapply deletions from the independent journal before a restored database serves reads. Record revision, operator, timestamps, failure rates, recovery time and outstanding reconciliation. Remove temporary grants after the drill.
