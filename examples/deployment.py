"""Render private Kubernetes resources from reviewed immutable inputs, without cluster access."""

import argparse
import ipaddress
import json
import re
from typing import Any


def render(
    mode: str,
    region: str,
    image: str,
    db_ip: str | None = None,
    *,
    metrics: bool = False,
    mcp_resource: str | None = None,
) -> dict[str, Any]:
    if mode not in ("review", "replay", "mcp") or not re.fullmatch(
        "[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?", region
    ):
        raise ValueError("Invalid service or region")
    if not re.fullmatch(r"[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("Use a reviewed registry digest")
    if (mode == "review") != bool(db_ip):
        raise ValueError("Only review needs database egress")
    name = "agentostat-" + mode
    labels = {"app.kubernetes.io/name": name, "agentostat.io/region": region}
    selector = {"matchLabels": labels}
    namespace = "agentostat-" + region

    def resource(api: str, kind: str, **spec: Any) -> dict[str, Any]:
        return dict(
            apiVersion=api,
            kind=kind,
            metadata=dict(namespace=namespace, name=name, labels=labels),
            spec=spec,
        )

    env: list[dict[str, Any]] = [
        dict(name="AGENTOSTAT_REGION", value=region),
        dict(name="AGENTOSTAT_POLICY_FILE", value="/run/agentostat/policy.json"),
    ]
    egress: list[dict[str, Any]] = []
    module = "identity"
    if mode == "mcp":
        if not mcp_resource or not re.fullmatch(
            r"https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:[.][a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+/mcp",
            mcp_resource,
        ):
            raise ValueError("Supply the canonical HTTPS MCP endpoint")
        module = "mcp_server"
        env.append(dict(name="AGENTOSTAT_MCP_RESOURCE", value=mcp_resource))
    elif mcp_resource is not None:
        raise ValueError("Only MCP accepts an MCP resource")
    if db_ip:
        ip = ipaddress.IPv4Address(db_ip)
        if not any(
            ip in ipaddress.IPv4Network(c)
            for c in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ):
            raise ValueError("Use a private database address")
        module = "review_server"
        env.append(
            dict(
                name="AGENTOSTAT_DATABASE_URL",
                valueFrom=dict(secretKeyRef=dict(name=name + "-database", key="url")),
            )
        )
        egress.append(
            dict(to=[dict(ipBlock=dict(cidr=f"{ip}/32"))], ports=[dict(protocol="TCP", port=5432)])
        )
        dns = dict(
            namespaceSelector={"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            podSelector={"matchLabels": {"k8s-app": "kube-dns"}},
        )
        egress.append(dict(to=[dns], ports=[dict(protocol=p, port=53) for p in ("UDP", "TCP")]))
    mounts = [dict(name="policy", mountPath="/run/agentostat", readOnly=True)]
    volumes = [dict(name="policy", secret=dict(secretName=name + "-policy", defaultMode=288))]
    if metrics:
        env.append(dict(name="AGENTOSTAT_METRICS_TOKEN_FILE", value="/run/metrics/token"))
        mounts.append(dict(name="metrics", mountPath="/run/metrics", readOnly=True))
        volumes.append(
            dict(
                name="metrics",
                secret=dict(
                    secretName=name + "-metrics",
                    defaultMode=288,
                    items=[dict(key="token", path="token")],
                ),
            )
        )
    container = dict(
        name=mode,
        image=image,
        imagePullPolicy="IfNotPresent",
        command=[
            "python",
            "-I",
            "-B",
            "-m",
            "uvicorn",
            f"quality_engine.{module}:app",
            "--factory",
            "--host",
            "0.0.0.0",
            "--port",
            "8080",
            "--no-proxy-headers",
            "--no-access-log",
            "--limit-concurrency",
            "32",
            "--timeout-graceful-shutdown",
            "15",
        ],
        env=env,
        ports=[dict(name="http", containerPort=8080)],
        resources=dict(
            requests=dict(cpu="250m", memory="256Mi"), limits=dict(cpu="1", memory="512Mi")
        ),
        securityContext=dict(
            readOnlyRootFilesystem=True,
            allowPrivilegeEscalation=False,
            capabilities=dict(drop=["ALL"]),
        ),
        volumeMounts=mounts,
        readinessProbe=dict(
            httpGet=dict(path="/readyz", port="http"), periodSeconds=5, timeoutSeconds=3
        ),
        livenessProbe=dict(
            httpGet=dict(path="/livez", port="http"),
            periodSeconds=15,
            timeoutSeconds=3,
            failureThreshold=4,
        ),
    )
    pod = dict(
        automountServiceAccountToken=False,
        enableServiceLinks=False,
        securityContext=dict(
            runAsNonRoot=True,
            runAsUser=10001,
            runAsGroup=10001,
            fsGroup=10001,
            seccompProfile=dict(type="RuntimeDefault"),
        ),
        containers=[container],
        terminationGracePeriodSeconds=30,
        volumes=volumes,
        topologySpreadConstraints=[
            dict(
                maxSkew=1,
                topologyKey="kubernetes.io/hostname",
                whenUnsatisfiable="DoNotSchedule",
                labelSelector=selector,
            )
        ],
    )
    allowed = dict(
        namespaceSelector={"matchLabels": {"kubernetes.io/metadata.name": "agentostat-ingress"}},
        podSelector={"matchLabels": {"app.kubernetes.io/name": "private-gateway"}},
    )
    items = [
        resource(
            "networking.k8s.io/v1",
            "NetworkPolicy",
            podSelector=selector,
            policyTypes=["Ingress", "Egress"],
            egress=egress,
            ingress=[{"from": [allowed], "ports": [dict(protocol="TCP", port=8080)]}],
        ),
        resource(
            "v1",
            "Service",
            type="ClusterIP",
            selector=labels,
            ports=[dict(name="http", port=8080, targetPort="http")],
        ),
        resource("policy/v1", "PodDisruptionBudget", minAvailable=1, selector=selector),
        resource(
            "apps/v1",
            "Deployment",
            selector=selector,
            replicas=2,
            progressDeadlineSeconds=300,
            revisionHistoryLimit=3,
            minReadySeconds=10,
            strategy=dict(type="RollingUpdate", rollingUpdate=dict(maxUnavailable=0, maxSurge=1)),
            template=dict(metadata=dict(labels=labels), spec=pod),
        ),
        resource(
            "autoscaling/v2",
            "HorizontalPodAutoscaler",
            scaleTargetRef=dict(apiVersion="apps/v1", kind="Deployment", name=name),
            minReplicas=2,
            maxReplicas=4,
            metrics=[
                dict(
                    type="Resource",
                    resource=dict(
                        name="cpu", target=dict(type="Utilization", averageUtilization=70)
                    ),
                )
            ],
        ),
    ]
    return dict(apiVersion="v1", kind="List", items=items)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["replay", "review", "mcp"])
    parser.add_argument("region")
    parser.add_argument("image")
    parser.add_argument("--db-ip")
    parser.add_argument("--mcp-resource")
    parser.add_argument("--metrics", action="store_true", help="Mount the separate scraper token")
    print(json.dumps(render(**vars(parser.parse_args())), indent=2))
