from typing import Any

import pytest

from examples.stack_check import PORTS, address, mappings


def test_disjoint_loopback_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list[dict[str, Any]] = [
        {
            "Service": service,
            "State": "running",
            "Publishers": [
                dict(TargetPort=port, PublishedPort=port + 20000, URL="127.0.0.1", Protocol="tcp")
            ],
        }
        for service, port in PORTS.items()
    ]
    for key, value in mappings(rows).items():
        monkeypatch.setenv(key, value)
    assert address(5432) == "127.0.0.1:25432"
    with pytest.raises(ValueError):
        mappings(rows[1:])
    for value in ("5432@remote", "-1", "70000", ""):
        monkeypatch.setenv("AGENTOSTAT_TEST_PORT_5432", value)
        with pytest.raises(ValueError):
            address(5432)
    rows[0]["Publishers"][0]["URL"] = "0.0.0.0"
    with pytest.raises(ValueError):
        mappings(rows)
