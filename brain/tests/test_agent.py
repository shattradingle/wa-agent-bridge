from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from brain.agent import AgentRunner, extract_reply
from brain.memory import Memory
from brain.protocol import BridgeResult
from brain.router import classify_route
from brain.server import BrainApp, Config, create_server


class Sender:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def __call__(self, text: str) -> BridgeResult:
        self.texts.append(text)
        return BridgeResult(f"id-{len(self.texts)}")


def make_script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "agent.sh"
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def make_runner(
    tmp_path: Path,
    script: Path,
    sender: Sender,
    *,
    ack_delay_s: float = 60.0,
    timeout: float = 20.0,
) -> tuple[Memory, AgentRunner]:
    memory = Memory(tmp_path / "chat.db")
    runner = AgentRunner(
        memory,
        sender,
        command=(str(script),),
        cwd=tmp_path,
        timeout=timeout,
        ack_delay_s=ack_delay_s,
        state_path=tmp_path / "STATE.md",
        context_path=tmp_path / "context.md",
    )
    return memory, runner


@pytest.mark.parametrize(
    ("text", "busy", "expected"),
    [
        ("yo whats up", False, "chat"),
        ("lol", False, "chat"),
        ("thanks", False, "chat"),
        ("should i pick postgres or sqlite", False, "chat"),
        ("what do you think about go vs rust", False, "chat"),
        ("wdym", False, "chat"),
        ("what do you mean", False, "chat"),
        ("stop", False, "chat"),
        ("stop", True, "cancel"),
        ("cancel it", True, "cancel"),
        ("nvm stop", True, "cancel"),
        ("stop by the shop later", True, "chat"),
        ("check the service logs", False, "agent"),
        ("how many dirs are in ~/projects", False, "agent"),
        ("what's in my inbox", False, "agent"),
        ("fix the failing test", False, "agent"),
        ("search docs for webhook", False, "agent"),
        ("! just do it", False, "agent"),
        ("run the build", False, "agent"),
        ("agent look at this", False, "agent"),
        ("chat what do you think", False, "chat"),
    ],
)
def test_classify_route(text: str, busy: bool, expected: str) -> None:
    assert classify_route(text, has_active_job=busy) == expected


def test_classify_route_blank_is_chat() -> None:
    assert classify_route("   ") == "chat"


def test_extract_reply_strips_harness_prefixes() -> None:
    raw = (
        "[agent] running in slot 1/2\n"
        "[runner] cache warm\n"
        "agent-runner: allowed\n"
        "checked the service and it is running fine.\n"
    )
    assert extract_reply(raw) == "checked the service and it is running fine."


def test_extract_reply_empty_returns_empty() -> None:
    assert extract_reply("[agent] running in slot 2/2\n") == ""


def test_fast_job_sends_only_final_reply(tmp_path: Path) -> None:
    script = make_script(
        tmp_path,
        'echo "[agent] running in slot 1/2"\n'
        'echo "[runner] ok"\n'
        'echo "there are 42 directories and the newest is service-api"\n',
    )
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender, ack_delay_s=5.0)
    try:
        result = runner.submit("count how many directories are in ~/projects")
        assert result.queued is False
        assert runner.wait_for_idle(10.0)
        assert sender.texts == ["there are 42 directories and the newest is service-api"]
        run = memory.latest_tool_run()
        assert run is not None and run.status == "ok" and run.exit_code == 0
        assert run.user_msg.startswith("count how many")
        assert memory.recent_messages(2)[-1].text == run.final_reply
    finally:
        memory.close()


def test_slow_job_acks_once_then_sends_final(tmp_path: Path) -> None:
    script = make_script(tmp_path, 'sleep 0.6\necho "slow answer is ready"\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender, ack_delay_s=0.2)
    try:
        runner.submit("check the logs")
        assert runner.wait_for_idle(10.0)
        assert sender.texts == ["on it", "slow answer is ready"]
    finally:
        memory.close()


def test_cancel_kills_process_group_and_records_run(tmp_path: Path) -> None:
    script = make_script(tmp_path, 'sleep 30\necho "never reached"\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender, ack_delay_s=60.0)
    try:
        result = runner.submit("run the long job")
        assert runner.is_busy()
        assert runner.cancel() == "stopped."
        assert runner.wait_for_idle(6.0), "worker must notice the killed group"
        run = memory.latest_tool_run()
        assert run is not None and run.id > 0
        assert run.status == "cancelled" and run.final_reply == "stopped."
        assert sender.texts == []
        assert "nothing running." == runner.cancel()
        assert result.job_id == run.id
    finally:
        memory.close()


def test_failed_job_records_exit_and_reports(tmp_path: Path) -> None:
    script = make_script(tmp_path, 'echo "boom: bad config"\nexit 3\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender)
    try:
        runner.submit("test the build")
        assert runner.wait_for_idle(10.0)
        run = memory.latest_tool_run()
        assert run is not None and run.status == "failed" and run.exit_code == 3
        assert "boom" in run.final_reply
    finally:
        memory.close()


def test_second_submit_queues_and_acknowledges(tmp_path: Path) -> None:
    script = make_script(tmp_path, 'sleep 0.4\necho "first done"\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender, ack_delay_s=60.0)
    try:
        first = runner.submit("run the first")
        second = runner.submit("run the second")
        assert second.queued is True and second.job_id != first.job_id
        assert sender.texts[0] == "finishing the last one first, queued this"
        assert runner.wait_for_idle(10.0)
        assert "first done" in sender.texts
        runs = memory.recent_tool_runs(5)
        assert [run.user_msg for run in runs] == ["run the second", "run the first"]
    finally:
        memory.close()


def test_missing_executable_reports_spawn_failure(tmp_path: Path) -> None:
    sender = Sender()
    memory, runner = make_runner(tmp_path, tmp_path / "nope.sh", sender)
    try:
        runner.submit("run the thing")
        assert runner.wait_for_idle(10.0)
        run = memory.latest_tool_run()
        assert run is not None and run.status == "spawn_failed"
        assert sender.texts and "could not start" in sender.texts[-1]
    finally:
        memory.close()


def test_unconfigured_agent_cmd_reports_spawn_failure(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("WA_BRAIN_AGENT_CMD", raising=False)
    sender = Sender()
    memory = Memory(tmp_path / "chat.db")
    runner = AgentRunner(
        memory,
        sender,
        cwd=tmp_path,
        state_path=tmp_path / "STATE.md",
        context_path=tmp_path / "context.md",
    )
    try:
        runner.submit("run the thing")
        assert runner.wait_for_idle(10.0)
        run = memory.latest_tool_run()
        assert run is not None and run.status == "spawn_failed"
        assert sender.texts and "WA_BRAIN_AGENT_CMD" in sender.texts[-1]
    finally:
        memory.close()


def test_wdym_context_uses_latest_tool_run(tmp_path: Path) -> None:
    script = make_script(tmp_path, 'echo "the service is on port 8832"\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender)
    config = Config(
        port=0,
        db_path=tmp_path / "chat.db",
        state_path=tmp_path / "STATE.md",
        context_path=tmp_path / "context.md",
        audio_tmp_dir=tmp_path / "tmp",
    )
    app = BrainApp(config, memory, sender=sender, runner=runner)
    try:
        runner.submit("check the service port")
        assert runner.wait_for_idle(10.0)
        context = app._context("wdym")
        assert context.tool_run
        assert "last agent run for: check the service port" in context.tool_run
        assert "8832" in context.tool_run
        assert len(context.tool_run) <= 800
        assert app._context("yo").tool_run == ""
    finally:
        memory.close()


class Live:
    def __init__(self, tmp_path: Path, runner: AgentRunner, sender: Sender) -> None:
        self.config = Config(
            port=0,
            db_path=tmp_path / "chat.db",
            state_path=tmp_path / "STATE.md",
            context_path=tmp_path / "context.md",
            audio_tmp_dir=tmp_path / "tmp",
        )
        self.memory = runner.memory
        self.sender = sender
        self.runner = runner
        self.app = BrainApp(
            self.config,
            self.memory,
            llm=lambda _t, _c, _d: "chat reply",
            sender=sender,
            runner=runner,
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

    def get(self, path: str) -> tuple[int, dict]:
        with urlopen(self.base + path, timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    def post(self, payload: dict) -> tuple[int, dict]:
        req = Request(
            self.base + "/inbound",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())


def test_http_inbound_routes_agent_and_jobs_endpoint(tmp_path: Path) -> None:
    script = make_script(tmp_path, 'echo "checked and all clear"\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender)
    live = Live(tmp_path, runner, sender)
    try:
        status, data = live.post({"id": "a1", "text": "check the systemd logs"})
        assert status == 200
        assert data["ok"] is True and data["async"] is True and data["reply"] == ""
        assert isinstance(data["job_id"], int)
        assert runner.wait_for_idle(10.0)
        assert sender.texts[-1] == "checked and all clear"

        status, jobs = live.get("/jobs")
        assert status == 200
        assert jobs["active"] is None
        assert jobs["recent"][0]["final_reply"] == "checked and all clear"

        status, chat = live.post({"id": "a2", "text": "yo whats up"})
        assert status == 200 and chat["reply"] == "chat reply" and "async" not in chat
    finally:
        live.close()
        memory.close()


def test_http_inbound_cancel_stops_active_job(tmp_path: Path) -> None:
    script = make_script(tmp_path, 'sleep 30\necho "never"\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender, ack_delay_s=60.0)
    live = Live(tmp_path, runner, sender)
    try:
        live.post({"id": "c1", "text": "run the long job"})
        assert runner.is_busy()
        status, data = live.post({"id": "c2", "text": "stop"})
        assert status == 200 and data["reply"] == "stopped."
        assert runner.wait_for_idle(6.0)
        assert memory.latest_tool_run().status == "cancelled"
        assert memory.recent_messages(2)[-1].text == "stopped."
    finally:
        live.close()
        memory.close()


def test_cancel_state_is_guarded_by_lock_and_skips_spawn(tmp_path: Path) -> None:
    marker = tmp_path / "spawned.flag"
    script = make_script(tmp_path, f'touch "{marker}"\necho "ran"\n')
    sender = Sender()
    memory, runner = make_runner(tmp_path, script, sender)
    try:
        with runner._lock:
            runner._cancel_id = 7
        assert runner._is_cancelled(7) is True
        assert runner._is_cancelled(8) is False

        # _start must observe the locked cancel state and avoid spawning.
        from brain.agent import AgentJob

        assert runner._start(AgentJob(7, "do work"), "prompt") is None
        assert not marker.exists()
    finally:
        memory.close()
