"""The HTTP receiver, console access rules and command line."""

import gzip
import json
import sys
from pathlib import Path

import httpx
import pytest
from ambient_fixtures import limit, project, truncated
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from quality_engine.ambient import server
from quality_engine.ambient.agent import Agent
from quality_engine.ambient.server import create_ambient_app
from quality_engine.ambient.store import Store
from quality_engine.replay.cli import main
from quality_engine.sdk import Observer
from quality_engine.tuning import config_path

TOKEN = "synthetic-console-token"
PROTOBUF = {"content-type": "application/x-protobuf"}


def export() -> bytes:
    memory = InMemorySpanExporter()
    observer = Observer("app", revision="r1", exporter=memory)
    with observer.model("<script>alert(1)</script>") as call:
        call.finish("length")
    return encode_spans(memory.get_finished_spans()).SerializeToString()


def client(agent: Agent, **options: str) -> httpx.AsyncClient:
    app = create_ambient_app(agent, token=TOKEN, interval=0, **options)  # type: ignore[arg-type]
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:4319"
    )


async def test_receiver_accepts_real_exports_and_bounds_bad_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = Agent(project(tmp_path), Store(tmp_path / "s.sqlite3"))
    async with client(agent) as http:
        raw = export()
        packed = {**PROTOBUF, "content-encoding": "gzip"}
        ok = await http.post("/v1/traces", content=gzip.compress(raw), headers=packed)
        assert ok.status_code == 200 and agent.store.totals()["pending"] == 1
        assert (await http.post("/v1/traces", content=raw)).status_code == 415
        for body, headers in ((b"junk", PROTOBUF), (b"junk", packed), (packed_cut(raw), packed)):
            assert (await http.post("/v1/traces", content=body, headers=headers)).status_code == 400
        monkeypatch.setattr(server, "MAX_DECODED", 100)
        bomb = gzip.compress(b"0" * 100_000)
        assert (await http.post("/v1/traces", content=bomb, headers=packed)).status_code == 400
        monkeypatch.setattr(server, "MAX_BODY", 10)
        assert (await http.post("/v1/traces", content=raw, headers=PROTOBUF)).status_code == 413
        assert agent.store.totals()["runs"] == 1


def packed_cut(raw: bytes) -> bytes:
    return gzip.compress(raw)[:-12]


async def test_an_ingest_token_cannot_open_the_console(tmp_path: Path) -> None:
    agent = Agent(project(tmp_path), Store(tmp_path / "s.sqlite3"))
    async with client(agent, ingest_token="app-token") as http:
        assert (
            await http.post("/v1/traces", content=export(), headers=PROTOBUF)
        ).status_code == 401
        headers = {**PROTOBUF, "authorization": "Bearer app-token"}
        assert (await http.post("/v1/traces", content=export(), headers=headers)).is_success
        assert (await http.get("/?token=app-token")).status_code == 401


async def test_console_requires_session_csrf_host_and_matching_digest(tmp_path: Path) -> None:
    agent = Agent(project(tmp_path, policy={}), Store(tmp_path / "s.sqlite3"))
    agent.store.add_steps(truncated(f"t{i}", i + 1) for i in range(3))
    (identifier,) = (await agent.tick()).proposed
    fix = agent.store.fix(identifier)
    path = f"/fixes/{identifier}/approve"
    async with client(agent) as http:
        assert (await http.get("/", headers={"host": "evil.example"})).status_code == 421
        assert (await http.get("/")).status_code == 401
        assert (await http.post(path, data={"digest": fix.digest})).status_code == 403
        assert (await http.get(f"/?token={TOKEN}")).status_code == 303
        home = await http.get("/")
        assert "1 change needs your decision" in home.text
        assert "default-src 'none'" in home.headers["content-security-policy"]
        assert (await http.post(path, data={"digest": fix.digest})).status_code == 403
        csrf = home.text.split("name=csrf value='")[1].split("'")[0]
        wrong = await http.post(path, data={"digest": "sha256:0", "csrf": csrf})
        assert wrong.status_code == 409 and limit(tmp_path) == 100
        assert (await http.post(path, data={"digest": fix.digest, "csrf": csrf})).is_redirect
        assert limit(tmp_path) == 200
        page = await http.get(f"/incidents/{fix.incident}")
        assert "Undo change" in page.text
        undo = f"/fixes/{identifier}/rollback"
        assert (await http.post(undo, data={"csrf": csrf})).is_redirect
        assert limit(tmp_path) == 100
        assert (await http.get("/incidents/nope")).status_code == 404


async def test_names_from_traces_are_escaped(tmp_path: Path) -> None:
    agent = Agent(project(tmp_path, policy={}), Store(tmp_path / "s.sqlite3"))
    async with client(agent) as http:
        for _ in range(2):
            await http.post("/v1/traces", content=export(), headers=PROTOBUF)
        await agent.tick()
        await http.get(f"/?token={TOKEN}")
        pages = [(await http.get("/")).text]
        pages.append((await http.get(f"/incidents/{agent.store.incidents()[0].id}")).text)
    assert all("&lt;script&gt;" in text and "<script" not in text for text in pages)


def test_scan_gives_ci_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    item = {"traceId": "a" * 32, "spanId": "b" * 16, "name": "tool", "status": {"code": 2}}
    path = tmp_path / "spans.json"
    path.write_text(json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [item]}]}]}))
    assert main(["scan", str(path), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["blocking"] == 1
    assert main(["scan", str(path), "--fail-on", "critical"]) == 0
    path.write_text("{}")
    assert main(["scan", str(path)]) == 2
    assert main(["scan", str(path), "--config", "missing.toml"]) == 2
    assert list(tmp_path.iterdir()) == [path]  # Scanning leaves nothing behind.


def test_command_line_review_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["status"]) == 2
    assert main(["init"]) == 0 and main(["init"]) == 2
    project(tmp_path)
    Path("agentostat.toml").write_text(
        '[source]\nsettle_seconds=0\n[[target]]\nid="limit"\nfile="agent.json"\nkind="number"\n'
        'pointer="/max_tokens"\nminimum=100\nmaximum=800\nfactor=2\nfixes=["truncated_output"]\n'
    )
    store = Store(tmp_path / ".agentostat" / "state.sqlite3")
    store.add_steps(truncated(f"t{i}", i + 1) for i in range(3))
    assert main(["watch", "--once"]) == 0
    fix = store.fixes()[0]
    capsys.readouterr()
    assert main(["show", fix.id]) == 0 and fix.digest in capsys.readouterr().out
    assert main(["approve", fix.id, "--digest", "wrong"]) == 2
    assert main(["approve", fix.id, "--digest", fix.digest, "--reviewer", "ada"]) == 0
    assert limit(tmp_path) == 200
    assert main(["status"]) == 0 and "observing a fix" in capsys.readouterr().out
    assert main(["rollback", fix.id]) == 0 and limit(tmp_path) == 100
    assert main(["ignore", fix.incident]) == 0
    assert main(["show", fix.incident]) == 0
    assert main(["show", "inc_none"]) == 2


def test_listening_beyond_this_machine_needs_an_ingest_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENTOSTAT_INGEST_TOKEN", raising=False)
    assert main(["watch", "--host", "0.0.0.0"]) == 2
    assert "AGENTOSTAT_INGEST_TOKEN" in capsys.readouterr().err


def test_staged_files_win_only_while_a_check_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.md").write_text("live")
    assert config_path("a.md", tmp_path).read_text() == "live"
    staged = tmp_path / "staged"
    staged.mkdir()
    (staged / "a.md").write_text("proposed")
    receipt = tmp_path / "receipt"
    monkeypatch.setenv("AGENTOSTAT_CONFIG_ROOT", str(staged))
    monkeypatch.setenv("AGENTOSTAT_CONFIG_RECEIPT", str(receipt))
    assert config_path("a.md", tmp_path).read_text() == "proposed"
    assert receipt.read_text() == "a.md\n"


def test_replay_errors_name_the_place_but_not_the_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "suite.jsonl"
    path.write_text('{"case_id": "SECRET VALUE", "envelope_version": "replay/v1"}\n')
    assert main(["replay", str(path)]) == 2
    message = capsys.readouterr().err
    assert "Line 1: " in message and "case_id" in message and "SECRET" not in message


def test_public_names_load_without_the_agent() -> None:
    import subprocess

    code = (
        "import sys, agentostat; agentostat.config_path; "
        "assert not any(m.startswith(('fastapi', 'quality_engine.ambient')) for m in sys.modules);"
        "[getattr(agentostat, n) for n in agentostat.__all__]"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
