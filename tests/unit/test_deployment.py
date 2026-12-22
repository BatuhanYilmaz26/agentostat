"""Stand-alone deployment contract checks with no cluster, network or credentials."""

import json
import subprocess
import sys
import unittest
from typing import Any


def render(
    mode: str,
    db: str = "",
    image: str = "registry.example/org/service@sha256:" + "a" * 64,
    *,
    metrics: bool = False,
    audience: str = "https://tools.example/mcp",
    region: str = "region-a",
) -> dict[str, Any]:
    command = [sys.executable, "-I", "examples/deployment.py", mode, region, image]
    if mode == "mcp":
        command.extend(["--mcp-resource", audience])
    if metrics:
        command.append("--metrics")
    if db:
        command.extend(["--db-ip", db])
    output = subprocess.run(command, capture_output=True, check=True)
    return {entry["kind"]: entry["spec"] for entry in json.loads(output.stdout)["items"]}


class DeploymentTest(unittest.TestCase):
    def test_isolation(self) -> None:
        for mode, ip in (("review", "10.1.1.3"), ("replay", ""), ("mcp", "")):
            with self.subTest(mode=mode):
                spec = render(mode, ip)
                deploy = spec["Deployment"]
                self.assertEqual(deploy["strategy"]["rollingUpdate"]["maxUnavailable"], 0)
                self.assertEqual(spec["HorizontalPodAutoscaler"]["maxReplicas"], 4)
                self.assertEqual(spec["PodDisruptionBudget"]["minAvailable"], 1)
                self.assertEqual(spec["Service"]["type"], "ClusterIP")
                self.assertEqual(spec["Service"]["selector"], deploy["selector"]["matchLabels"])
                pod = deploy["template"]["spec"]
                self.assertFalse(pod["automountServiceAccountToken"])
                self.assertTrue(pod["securityContext"]["runAsNonRoot"])
                (container,) = pod["containers"]
                self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
                self.assertEqual(container["readinessProbe"]["httpGet"]["path"], "/readyz")
                if mode == "mcp":
                    self.assertIn("quality_engine.mcp_server:app", container["command"])
                    self.assertIn(
                        dict(name="AGENTOSTAT_MCP_RESOURCE", value="https://tools.example/mcp"),
                        container["env"],
                    )
                policy = spec["NetworkPolicy"]
                self.assertEqual(policy["podSelector"], deploy["selector"])
                egress = policy["egress"]
                if ip:
                    self.assertEqual(egress[0]["to"], [dict(ipBlock=dict(cidr=ip + "/32"))])
                    self.assertEqual(egress[0]["ports"], [dict(protocol="TCP", port=5432)])
                else:
                    self.assertEqual(egress, [])
                    self.assertNotIn("DATABASE_URL", str(pod))

    def test_metrics_does_not_widen_ingress(self) -> None:
        for mode, ip in (("review", "10.1.1.3"), ("replay", ""), ("mcp", "")):
            plain = render(mode, ip)
            spec = render(mode, ip, metrics=True)
            self.assertEqual(plain["NetworkPolicy"], spec["NetworkPolicy"])
            self.assertNotIn("METRICS_TOKEN", str(plain))
            pod = spec["Deployment"]["template"]["spec"]
            (container,) = pod["containers"]
            mount = container["volumeMounts"][-1]
            self.assertTrue(mount["readOnly"])
            self.assertNotIn("subPath", mount)
            self.assertEqual(
                container["env"][-1],
                dict(name="AGENTOSTAT_METRICS_TOKEN_FILE", value=mount["mountPath"] + "/token"),
            )
            volume = pod["volumes"][-1]
            self.assertEqual(volume["name"], mount["name"])
            self.assertEqual(
                volume["secret"],
                dict(
                    secretName="agentostat-" + mode + "-metrics",
                    defaultMode=288,
                    items=[dict(key="token", path="token")],
                ),
            )

    def test_bad_targets(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            render("replay", region="invalid-")
        for unsafe in (
            "http://example.org/mcp",
            "https://a@b.example/mcp",
            "https://tools.example/mcp#fragment",
            "",
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                render("mcp", audience=unsafe)
        for args in (
            ("mcp", "10.0.0.3"),
            ("replay", "", "unversioned"),
            ("review", ""),
            ("review", "8.8.8.8"),
            ("replay", "10.0.0.3"),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                render(*args)

    def test_dockerfile_hardening(self) -> None:
        from pathlib import Path

        text = Path("deploy/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("USER 10001:10001", text)
        self.assertIn("--extra server --no-default-groups", text)
        self.assertIn("--require-hashes", text)
        self.assertIn('"python", "-I", "-B"', text)
        self.assertNotIn("cx-lab", text)
        self.assertNotIn("orjson", text)


if __name__ == "__main__":
    unittest.main()
