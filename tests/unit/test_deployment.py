"""Stand-alone deployment contract checks with no cluster, network or credentials."""

import json
import subprocess
import sys
import unittest
from typing import Any


def render(
    mode: str, db: str = "", image: str = "registry.example/org/service@sha256:" + "a" * 64
) -> dict[str, Any]:
    command = [sys.executable, "-I", "examples/deployment.py", mode, "region-a", image]
    if db:
        command.extend(["--db-ip", db])
    output = subprocess.run(command, capture_output=True, check=True)
    return {entry["kind"]: entry["spec"] for entry in json.loads(output.stdout)["items"]}


class DeploymentTest(unittest.TestCase):
    def test_isolation(self) -> None:
        for mode, ip in (("review", "10.1.1.3"), ("replay", "")):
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
                policy = spec["NetworkPolicy"]
                self.assertEqual(policy["podSelector"], deploy["selector"])
                egress = policy["egress"]
                if ip:
                    self.assertEqual(egress[0]["to"], [dict(ipBlock=dict(cidr=ip + "/32"))])
                    self.assertEqual(egress[0]["ports"], [dict(protocol="TCP", port=5432)])
                else:
                    self.assertEqual(egress, [])
                    self.assertNotIn("DATABASE_URL", str(pod))

    def test_bad_targets(self) -> None:
        for args in (
            ("replay", "", "unversioned"),
            ("review", ""),
            ("review", "8.8.8.8"),
            ("replay", "10.0.0.3"),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                render(*args)


if __name__ == "__main__":
    unittest.main()
