import json
import subprocess
import sys


def test_causal_runner() -> None:
    for args, code in [([], 0), (["--regressions"], 1)]:
        result = subprocess.run(
            [sys.executable, "-m", "examples.span_evaluation", *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == code, result.stderr
        rows = json.loads(result.stdout)
        assert all(all(rows[k].values()) for k in ("ordinary", "retry"))
        if args:
            for k in ("late", "missing", "detached"):
                assert rows[k] == dict(causal_order=False, terminal_state=True)
            assert rows["duplicate"] == dict(causal_order=True, terminal_state=False)
