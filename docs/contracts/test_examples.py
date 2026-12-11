"""Black-box checks for the documented example. No external dependencies."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).parent


class FileModeTests(unittest.TestCase):
    def test_file_inputs(self) -> None:
        row = json.dumps(json.loads((HERE / "candidate.jsonl").read_text(encoding="utf-8")))
        inputs = {
            "corrected": (row, 0),
            "mixed": ((HERE / "cases.jsonl").read_text(encoding="utf-8"), 1),
            "truncated": (row.replace("true", "false"), 1),
            "failed": (row.replace("passed", "failed"), 1),
            "empty": ("", 2),
            "array": ("[]", 2),
            "null": ("null", 2),
            "invalid number": ("NaN", 2),
            "numeric completeness": (row.replace("true", "1"), 2),
            "version": (row.replace("build/v1", "build/v2"), 2),
            "boolean sequence": (row.replace('"seq": 1', '"seq": true'), 2),
            "duplicate id": (row.replace('"e2"', '"e1"'), 2),
            "ambiguous order": (row.replace('"seq": 2', '"seq": 1'), 2),
            "mixed scopes": (row.replace("demo-run", "other", 1), 2),
            "missing claim": (row.replace("claimed", "passed"), 2),
            "duplicate key": (row.replace('"case":', '"case":"dup","case":'), 2),
            "duplicate case": (row + "\n" + row, 2),
            "oversize": (row + " " * 16384, 2),
            "too many cases": (
                "\n".join(row.replace("corrected", f"case{i}") for i in range(1025)),
                2,
            ),
            "too deep": ("[" * 1300 + "]" * 1300, 2),
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "check.jsonl"
            for name, (data, expected) in inputs.items():
                with self.subTest(name=name):
                    path.write_bytes(data.encode("utf-8"))
                    run = subprocess.run(
                        [sys.executable, str(HERE / "check_examples.py"), str(path)],
                        capture_output=True,
                        timeout=10,
                    )
                    self.assertEqual(run.returncode, expected, run.stderr)
                    if expected == 2:
                        self.assertEqual(run.stdout, b"")
                        self.assertIn(b"No release decision", run.stderr)


if __name__ == "__main__":
    unittest.main()
