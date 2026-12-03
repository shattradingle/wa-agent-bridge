from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from brain.llm import LLMError
from brain.memory import Memory
from brain.server import BrainApp, BridgeError, BridgeResult, Config, create_server


class FakeSender:
    def __init__(self, fail: bool = False) -> None:
        self.texts: list[str] = []
        self.fail = fail

    def __call__(self, text: str) -> BridgeResult:
        if self.fail:
            raise BridgeError("bridge down")
        self.texts.append(text)
        return BridgeResult("sent-1")


class LiveBrain:
    def __init__(self, tmp_path: Path, *, fail_sender: bool = False, llm=None) -> None:
        self.config = Config(
            port=0,
            db_path=tmp_path / "chat.db",
            state_path=tmp_path / "STATE.md",
            context_path=tmp_path / "context.md",
            audio_tmp_dir=tmp_path / "tmp",
            cooldown_s=1800.0,
        )
        self.memory = Memory(self.config.db_path)
        self.sender = FakeSender(fail=fail_sender)
        self.app = BrainApp(
            self.config,
            self.memory,
            llm=llm or (lambda _text, _ctx, _detail: "**Hey** — see /home/operator/STATE.md"),
            sender=self.sender,
        )
        self.server: ThreadingHTTPServer = create_server(self.config, self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base = f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.memory.close()

    def get(self, path: str) -> tuple[int, dict]:
        with urlopen(self.base + path, timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    def post(self, path: str, payload: dict, timeout: float = 5.0) -> tuple[int, dict]:
        req = Request(
            self.base + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def post_raw(self, path: str, raw: bytes) -> tuple[int, dict]:
        req = Request(
            self.base + path,
            data=raw,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())


@pytest.fixture
def live(tmp_path: Path):
    brain = LiveBrain(tmp_path)
    yield brain
    brain.close()


def test_http_health(live: LiveBrain) -> None:
    status, data = live.get("/health")
    assert status == 200
    assert data["ok"] is True
    assert data["service"] == "wa-agent-brain"


def test_http_notify_suppressed_vs_sent(live: LiveBrain) -> None:
    status, refused = live.post("/notify", {"kind": "cron", "summary": "build failed"})
    assert status == 200
    assert refused == {"ok": True, "sent": False, "status": "suppressed"}
    assert live.sender.texts == []

    status, sent = live.post("/notify", {"kind": "money_reply", "summary": "invoice paid"})
    assert status == 200
    assert sent["sent"] is True and sent["status"] == "sent"
    assert len(live.sender.texts) == 1
    assert "/home" not in live.sender.texts[0]

    status, batched = live.post("/notify", {"kind": "decision_now", "summary": "pick target"})
    assert batched["sent"] is True
    status, batched = live.post("/notify", {"kind": "decision_now", "summary": "pick target"})
    assert batched == {"ok": True, "sent": False, "status": "batched"}

    status, suppressed = live.get("/suppressed")
    assert status == 200
    assert any(item["kind"] == "cron" for item in suppressed["items"])


def test_http_notify_ignored_item_is_paused(live: LiveBrain) -> None:
    live.memory.add_pending("decision_now", "pick target", "", "ignored")
    status, data = live.post("/notify", {"kind": "decision_now", "summary": "pick target"})
    assert status == 200
    assert data["status"] == "paused"
    assert live.sender.texts == []


def test_http_notify_send_failure(tmp_path: Path) -> None:
    brain = LiveBrain(tmp_path, fail_sender=True)
    try:
        status, data = brain.post("/notify", {"kind": "money_reply", "summary": "paid"})
        assert status == 502
        assert data["status"] == "retry_send"
        item = brain.memory.list_pending()[0]
        assert item.status == "retry_send"
        assert item.next_attempt is not None
    finally:
        brain.close()


def test_http_inbound_reply_saved_and_sanitized(live: LiveBrain) -> None:
    status, data = live.post("/inbound", {"id": "wa-1", "text": "yo whats up", "timestamp": 1.0})
    assert status == 200
    assert data["ok"] is True
    assert "**" not in data["reply"] and "/home" not in data["reply"]
    assert "\u2014" not in data["reply"]

    messages = live.memory.recent_messages(12)
    assert messages[-2].role == "user" and messages[-2].wa_id == "wa-1"
    assert messages[-1].role == "assistant"
    assert messages[-1].text == data["reply"]


def test_http_inbound_quoted_reaches_prompt(live: LiveBrain) -> None:
    seen: list[str] = []

    def capture(_text: str, context, _detail: bool) -> str:
        seen.append(context.quoted)
        return "ok"

    live.app.llm = capture
    status, data = live.post(
        "/inbound",
        {"text": "wdym", "quoted": "ship the build tonight", "timestamp": 3.0},
    )
    assert status == 200
    assert seen == ["ship the build tonight"]
    assert data["reply"] == "ok"


def test_http_inbound_approval_transition(live: LiveBrain) -> None:
    item_id = live.memory.add_pending("decision_now", "ship the reply", "", "open")
    status, data = live.post("/inbound", {"text": "yes do it", "timestamp": 2.0})
    assert status == 200
    assert data["pending_resolved"] == item_id
    assert live.memory.latest_pending(("open", "batched")) is None
    assert live.memory.latest_pending(("approved",)).id == item_id


def test_http_inbound_malformed(live: LiveBrain) -> None:
    status, data = live.post_raw("/inbound", b"{bad")
    assert status == 400 and data["ok"] is False
    status, data = live.post("/inbound", {"text": 5})
    assert status == 400
    status, data = live.post("/inbound", {})
    assert status == 400 and data["ok"] is False
    status, data = live.post("/notify", {"kind": "cron"})
    assert status == 400 and data["ok"] is False


def test_http_llm_failure_stores_no_assistant_reply(tmp_path: Path) -> None:
    def broken(_text, _ctx, _detail):
        raise LLMError("no route")

    brain = LiveBrain(tmp_path, llm=broken)
    try:
        status, data = brain.post("/inbound", {"text": "hello", "timestamp": 1.0})
        assert status == 502 and data["ok"] is False
        roles = [m.role for m in brain.memory.recent_messages(12)]
        assert "assistant" not in roles
    finally:
        brain.close()


def test_pending_endpoint_and_memory_reload(tmp_path: Path) -> None:
    brain = LiveBrain(tmp_path)
    try:
        brain.post("/notify", {"kind": "stale_check", "summary": "old thread"})
        status, data = brain.get("/pending")
        assert status == 200
        assert data["items"][0]["kind"] == "stale_check"
    finally:
        brain.close()

    reopened = Memory(tmp_path / "chat.db")
    try:
        assert reopened.list_pending()[0].kind == "stale_check"
    finally:
        reopened.close()


def test_http_voice_note_transcribed_and_cleaned(tmp_path: Path) -> None:
    live = LiveBrain(tmp_path)
    try:
        live.config.audio_tmp_dir.mkdir(parents=True, exist_ok=True)
        audio = live.config.audio_tmp_dir / "in-1.ogg"
        audio.write_bytes(b"fake")
        seen: list[str] = []
        live.app.transcriber = lambda path: (seen.append(path), "hello from voice")[1]
        live.app.llm = lambda text, _ctx, _detail: f"heard: {text}"
        status, data = live.post(
            "/inbound", {"id": "v1", "audio_path": str(audio), "timestamp": 4.0}
        )
        assert status == 200
        assert data["reply"] == "heard: hello from voice"
        assert seen == [str(audio)]
        assert not audio.exists(), "brain must delete the downloaded voice note"
    finally:
        live.close()


def test_http_voice_note_stt_failure_returns_502(tmp_path: Path) -> None:
    from brain.stt import STTError

    live = LiveBrain(tmp_path)
    try:
        live.config.audio_tmp_dir.mkdir(parents=True, exist_ok=True)
        audio = live.config.audio_tmp_dir / "in-2.ogg"
        audio.write_bytes(b"fake")

        def broken(_path: str) -> str:
            raise STTError("whisper down")

        live.app.transcriber = broken
        status, data = live.post("/inbound", {"audio_path": str(audio)})
        assert status == 502 and data["ok"] is False
        assert not audio.exists()
        assert live.memory.recent_messages(12) == []
    finally:
        live.close()


def test_http_audio_path_outside_temp_dir_rejected(live: LiveBrain) -> None:
    outside = live.config.db_path.parent / "evil.ogg"
    outside.write_bytes(b"x")
    status, data = live.post("/inbound", {"audio_path": str(outside)})
    assert status == 400 and data["ok"] is False
    assert outside.exists()


def test_http_audio_path_temp_dir_itself_rejected(live: LiveBrain) -> None:
    live.config.audio_tmp_dir.mkdir(parents=True, exist_ok=True)
    status, data = live.post("/inbound", {"audio_path": str(live.config.audio_tmp_dir)})
    assert status == 400 and data["ok"] is False
    assert live.config.audio_tmp_dir.is_dir()


def test_http_inbound_cancel_while_idle_returns_runner_reply(
    live: LiveBrain, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Simulate an active job finishing between route classification and cancel():
    # is_busy() reports True, then AgentRunner.cancel() sees no active job.
    monkeypatch.setattr(live.app.runner, "is_busy", lambda: True)
    status, data = live.post("/inbound", {"id": "c-idle", "text": "stop"})
    assert status == 200
    assert data["ok"] is True
    assert data["reply"] == "nothing running."
    assert live.memory.recent_messages(2)[-1].text == "nothing running."
