from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from brain.memory import Memory
from brain.protocol import BridgeError, InboundRequest, post_bridge
from brain.server import BrainApp, BridgeResult, Config, create_server

PROTOCOL_DIR = Path(__file__).resolve().parents[2] / "protocol"


def load_fixtures() -> dict:
    return json.loads((PROTOCOL_DIR / "fixtures.json").read_text(encoding="utf-8"))


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_protocol_schema_has_wire_defs() -> None:
    schema = json.loads((PROTOCOL_DIR / "schema.json").read_text(encoding="utf-8"))
    defs = schema["$defs"]
    for key in ("inbound_request", "inbound_response", "send_request", "send_response"):
        assert key in defs


@pytest.mark.parametrize("case", load_fixtures()["inbound"]["valid"], ids=lambda c: c["name"])
def test_contract_inbound_valid(tmp_path: Path, case: dict) -> None:
    raw = json.dumps(case["payload"]).encode("utf-8")
    parsed = InboundRequest.parse(raw)
    exp = case["expected"]
    assert parsed.wa_id == exp["id"]
    assert parsed.text == exp["text"]
    assert parsed.quoted == exp["quoted"]
    assert parsed.audio_path == exp["audio_path"]
    assert parsed.timestamp == float(exp["timestamp"])

    config = Config(
        port=0,
        db_path=tmp_path / "chat.db",
        state_path=tmp_path / "STATE.md",
        context_path=tmp_path / "context.md",
        audio_tmp_dir=tmp_path / "tmp",
    )
    config.audio_tmp_dir.mkdir(parents=True, exist_ok=True)
    memory = Memory(config.db_path)
    expected_reply = case["brain_response"]["reply"]
    app = BrainApp(
        config,
        memory,
        llm=lambda _t, _c, _d: expected_reply,
        sender=lambda _text: BridgeResult("sent-1"),
        transcriber=lambda _path: "hello from voice",
    )
    server = create_server(config, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        payload = dict(case["payload"])
        if payload.get("audio_path"):
            audio = config.audio_tmp_dir / Path(payload["audio_path"]).name
            audio.write_bytes(b"fake-ogg")
            payload["audio_path"] = str(audio)
        status, body = _post_json(f"http://{host}:{port}/inbound", payload)
        assert status == 200
        assert body["ok"] is case["brain_response"]["ok"]
        assert body["reply"] == expected_reply
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        memory.close()


@pytest.mark.parametrize("case", load_fixtures()["inbound"]["invalid"], ids=lambda c: c["name"])
def test_contract_inbound_invalid(tmp_path: Path, case: dict) -> None:
    raw = json.dumps(case["payload"]).encode("utf-8")
    with pytest.raises(ValueError):
        InboundRequest.parse(raw)

    config = Config(
        port=0,
        db_path=tmp_path / "chat.db",
        state_path=tmp_path / "STATE.md",
        context_path=tmp_path / "context.md",
        audio_tmp_dir=tmp_path / "tmp",
    )
    memory = Memory(config.db_path)
    app = BrainApp(
        config,
        memory,
        llm=lambda _t, _c, _d: "ok",
        sender=lambda _text: BridgeResult("sent-1"),
    )
    server = create_server(config, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        status, body = _post_json(f"http://{host}:{port}/inbound", case["payload"])
        assert status == case["expected_status"]
        assert body["ok"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        memory.close()


def test_contract_send_roundtrip() -> None:
    fixtures = load_fixtures()["send"]
    valid_case = fixtures["valid"][0]
    invalid_case = fixtures["invalid"][0]
    seen_requests: list[dict] = []

    class BridgeStub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req_obj = json.loads(self.rfile.read(length))
            seen_requests.append(req_obj)
            if req_obj.get("text"):
                status = valid_case["expected_status"]
                body = json.dumps(valid_case["response"]).encode("utf-8")
            else:
                status = invalid_case["expected_status"]
                body = json.dumps(invalid_case["response"]).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), BridgeStub)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    host, port = srv.server_address
    base = f"http://{host}:{port}"
    try:
        res = post_bridge(base, valid_case["request"]["text"])
        assert res.id == valid_case["response"]["id"]
        assert seen_requests[-1] == valid_case["request"]

        with pytest.raises(BridgeError):
            post_bridge(base, invalid_case["request"]["text"])
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
