from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agent import AgentRunner
from .config import DEFAULT_AUDIO_TMP, Config
from .context import (
    read_context,
    read_state,
    search_context,
    tool_run_trace,
)
from .gate import approval_intent, evaluate
from .llm import LLMError, PromptContext, generate_reply
from .memory import Memory
from .protocol import (
    BridgeError,
    BridgeResult,
    InboundRequest,
    NotifyRequest,
    post_bridge,
)
from .router import classify_route
from .sanitize import notification_line, sanitize_text, wants_detail
from .stt import STTError, transcribe_audio
from .worker import RETRY_SCHEDULE, Worker

MAX_BODY = 1 << 20
log = logging.getLogger("wa-agent-brain")

__all__ = [
    "BrainApp",
    "BridgeError",
    "BridgeResult",
    "Config",
    "DEFAULT_AUDIO_TMP",
    "InboundRequest",
    "NotifyRequest",
    "create_server",
    "main",
]


class BrainApp:
    def __init__(
        self,
        config: Config,
        memory: Memory,
        *,
        llm: Callable[[str, PromptContext, bool], str] | None = None,
        sender: Callable[[str], BridgeResult] | None = None,
        transcriber: Callable[[str], str] | None = None,
        runner: AgentRunner | None = None,
    ) -> None:
        self.config = config
        self.memory = memory
        self.llm = llm or self._default_llm
        self.sender = sender or self._send_via_bridge
        self.transcriber = transcriber or transcribe_audio
        self.runner = runner or AgentRunner(
            memory,
            self.sender,
            timeout=config.agent_timeout_s,
            ack_delay_s=config.agent_ack_delay_s,
            state_path=config.state_path,
            context_path=config.context_path,
        )
        self.start = time.time()

    def _send_via_bridge(self, text: str) -> BridgeResult:
        return post_bridge(self.config.bridge_url, text, self.config.bridge_timeout_s)

    def _default_llm(self, text: str, context: PromptContext, allow_detail: bool) -> str:
        return generate_reply(text, context, allow_detail=allow_detail)

    def _context(self, text: str, quoted: str = "") -> PromptContext:
        turns = tuple((m.role, m.text) for m in self.memory.recent_messages(12))
        pending = tuple(
            f"{item.kind}: {item.summary}"
            for item in self.memory.list_pending(20)
            if item.status in {"open", "batched"}
        )
        return PromptContext(
            turns=turns,
            pending=pending,
            state=read_state(self.config.state_path),
            context_note=read_context(self.config.context_path),
            quoted=quoted,
            context_hits=search_context(text),
            tool_run=tool_run_trace(self.memory.latest_tool_run()) if wants_detail(text) else "",
        )

    def _safe_audio_path(self, path: str) -> Path:
        base = self.config.audio_tmp_dir.resolve()
        resolved = Path(path).resolve()
        if resolved == base or not resolved.is_relative_to(base) or resolved.is_dir():
            raise ValueError("audio_path must be a file inside the bridge temp dir")
        return resolved

    def _resolve_text(self, req: InboundRequest) -> str:
        if not req.audio_path:
            return req.text
        path = self._safe_audio_path(req.audio_path)
        try:
            transcript = self.transcriber(str(path))
        finally:
            # The bridge hands us a file it no longer owns; never leave it behind.
            path.unlink(missing_ok=True)
        if not transcript:
            raise STTError("voice note had no speech")
        return f"{req.text} {transcript}".strip()

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "wa-agent-brain",
            "uptime_s": int(time.time() - self.start),
            "db": str(self.memory.path),
        }

    def inbound(self, req: InboundRequest) -> tuple[int, dict[str, Any]]:
        try:
            text = self._resolve_text(req)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        except STTError as exc:
            log.warning("transcription failed: %s", exc)
            return 502, {"ok": False, "error": str(exc)}
        self.memory.add_message("user", text, req.timestamp, req.wa_id or None)
        route = classify_route(text, has_active_job=self.runner.is_busy())
        if route == "cancel":
            self.runner.cancel()
            self.memory.add_message("assistant", "stopped.")
            return 200, {"ok": True, "reply": "stopped."}
        resolved: int | None = None
        intent = approval_intent(text)
        if intent:
            pending = self.memory.latest_pending(("open", "batched"))
            if pending:
                self.memory.update_pending_status(pending.id, intent)
                resolved = pending.id
                if intent == "approved" and pending.action_cmd:
                    result = self.runner.submit(pending.action_cmd)
                    return 200, {
                        "ok": True,
                        "reply": "",
                        "async": True,
                        "job_id": result.job_id,
                    }
        if route == "agent":
            result = self.runner.submit(text, quoted=req.quoted)
            return 200, {
                "ok": True,
                "reply": "",
                "async": True,
                "job_id": result.job_id,
            }
        allow_detail = wants_detail(text)
        try:
            raw = self.llm(text, self._context(text, req.quoted), allow_detail)
        except LLMError as exc:
            log.warning("llm failed: %s", exc)
            return 502, {"ok": False, "error": str(exc)}
        reply = sanitize_text(raw, allow_detail=allow_detail)
        self.memory.add_message("assistant", reply)
        return 200, {"ok": True, "reply": reply, "pending_resolved": resolved}

    def notify(self, req: NotifyRequest) -> tuple[int, dict[str, Any]]:
        now = time.time()
        decision = evaluate(
            req.kind,
            ignored=self.memory.ignored_pending(req.kind, req.summary),
            now=now,
            last_batch_ts=self.memory.get_meta_float("last_batch_ts"),
            cooldown_s=self.config.cooldown_s,
        )
        if decision.status == "suppressed":
            self.memory.add_suppressed(req.kind, req.summary, "kind not allowed")
            self.memory.add_pending(req.kind, req.summary, req.detail, "suppressed")
            return 200, {"ok": True, "sent": False, "status": "suppressed"}
        if decision.status == "paused":
            self.memory.add_suppressed(req.kind, req.summary, "pending item ignored")
            return 200, {"ok": True, "sent": False, "status": "paused"}
        if decision.status == "batched":
            self.memory.add_pending(req.kind, req.summary, req.detail, "batched")
            return 200, {"ok": True, "sent": False, "status": "batched"}

        line = notification_line(req.kind, req.summary, req.detail)
        try:
            result = self.sender(line)
        except BridgeError as exc:
            log.warning("bridge send failed, queued retry: %s", exc)
            self.memory.add_pending(
                req.kind,
                req.summary,
                req.detail,
                "retry_send",
                next_attempt=now + RETRY_SCHEDULE[0],
            )
            return 502, {
                "ok": False,
                "sent": False,
                "status": "retry_send",
                "error": str(exc),
            }
        status = "sent" if decision.urgent else "open"
        self.memory.add_pending(req.kind, req.summary, req.detail, status)
        if not decision.urgent:
            self.memory.set_meta("last_batch_ts", str(now))
        return 200, {"ok": True, "sent": True, "status": "sent", "id": result.id}

    def pending(self) -> dict[str, Any]:
        return {"ok": True, "items": [asdict(item) for item in self.memory.list_pending()]}

    def suppressed(self) -> dict[str, Any]:
        return {"ok": True, "items": [asdict(item) for item in self.memory.list_suppressed()]}

    def jobs(self) -> dict[str, Any]:
        return {
            "ok": True,
            "active": self.runner.active_job(),
            "recent": [asdict(run) for run in self.memory.recent_tool_runs(5)],
        }


class Handler(BaseHTTPRequestHandler):
    server: BrainServer

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        try:
            status, payload = self._route(method)
        except ValueError as exc:
            status, payload = 400, {"ok": False, "error": str(exc)}
        self._send(status, payload)

    def _route(self, method: str) -> tuple[int, dict[str, Any]]:
        app = self.server.app
        path = self.path.split("?", 1)[0]
        if method == "GET" and path == "/health":
            return 200, app.health()
        if method == "GET" and path == "/pending":
            return 200, app.pending()
        if method == "GET" and path == "/suppressed":
            return 200, app.suppressed()
        if method == "GET" and path == "/jobs":
            return 200, app.jobs()
        if method == "POST" and path == "/inbound":
            return app.inbound(InboundRequest.parse(self._body()))
        if method == "POST" and path == "/notify":
            return app.notify(NotifyRequest.parse(self._body()))
        return 404, {"ok": False, "error": "not found"}

    def _body(self) -> bytes:
        header = self.headers.get("Content-Length")
        if header is None:
            raise ValueError("content-length required")
        try:
            length = int(header)
        except ValueError as exc:
            raise ValueError("bad content-length") from exc
        if length < 0 or length > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("truncated body")
        return raw

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError) as exc:
            log.warning("client dropped response: %s", exc)


class BrainServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: BrainApp) -> None:
        super().__init__(address, Handler)
        self.app = app


def create_server(config: Config, app: BrainApp) -> BrainServer:
    return BrainServer((config.host, config.port), app)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    config = Config.from_env()
    config.audio_tmp_dir.mkdir(parents=True, exist_ok=True)
    memory = Memory(config.db_path)
    app = BrainApp(config, memory)
    worker = Worker(memory, app.sender, cooldown_s=config.cooldown_s)
    stop = threading.Event()
    thread = threading.Thread(target=worker.run, args=(stop,), daemon=True)
    thread.start()
    server = create_server(config, app)
    log.info("brain listening on %s:%s", config.host, config.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("brain stopped")
    finally:
        stop.set()
        server.server_close()
        memory.close()


if __name__ == "__main__":
    main()
