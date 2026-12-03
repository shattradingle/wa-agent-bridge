from __future__ import annotations

import logging
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .context import DEFAULT_CONTEXT, DEFAULT_STATE, read_context, read_state
from .memory import Memory
from .protocol import BridgeError
from .sanitize import sanitize_text

log = logging.getLogger("wa-agent-brain")

# Headless agent wrappers often prepend status banners to stdout; strip them
# before sending a concise plain-text reply back over WhatsApp.
_HARNESS_PREFIXES = (
    "[agent]",
    "[runner]",
    "agent-runner:",
    "... [",
)
_SAFETY = (
    "safety gates, non-negotiable: never spend money; never send messages or emails to "
    "external contacts without explicit confirmation (draft them instead); never delete "
    "data destructively without archiving; never print or exfiltrate raw secrets such as "
    ".env files, private keys, or credential stores."
)
_OUTPUT = (
    "whatsapp output: end with 1-4 short lowercase plain-text sentences that answer the "
    "request directly using real observed results. no markdown headers, no code fences, "
    "no bullet walls, no filler, no bluffing. if something failed, say what failed."
)
_ROLE = (
    "you are an assistant executing a live request from the operator over whatsapp. "
    "inspect the workspace, run the relevant commands or tests, and report what you "
    "actually observed instead of guessing."
)


def default_agent_cmd() -> tuple[str, ...]:
    raw = os.environ.get("WA_BRAIN_AGENT_CMD", "").strip()
    return tuple(shlex.split(raw)) if raw else ()


@dataclass(frozen=True)
class AgentJob:
    id: int
    user_msg: str
    quoted: str = ""


@dataclass(frozen=True)
class SubmitResult:
    job_id: int
    queued: bool


def extract_reply(raw: str) -> str:
    """Pull the human answer out of a harness transcript."""
    lines = [line for line in raw.splitlines() if not line.lstrip().startswith(_HARNESS_PREFIXES)]
    cleaned = sanitize_text("\n".join(lines), allow_detail=False, max_chars=700)
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", cleaned) if part.strip()]
    return " ".join(sentences[-4:])[:600].strip()


def build_task_prompt(
    user_msg: str,
    *,
    memory: Memory,
    quoted: str = "",
    state_path: Path | str = DEFAULT_STATE,
    context_path: Path | str = DEFAULT_CONTEXT,
) -> str:
    chunks = [_ROLE, _SAFETY, _OUTPUT]
    turns = memory.recent_messages(8)
    if turns:
        labels = {"user": "operator", "assistant": "assistant"}
        chunks.append(
            "recent whatsapp:\n"
            + "\n".join(f"{labels.get(m.role, m.role)}: {m.text[:400]}" for m in turns)
        )
    if quoted:
        chunks.append("replying to: " + quoted[:300])
    latest = memory.latest_tool_run()
    if latest is not None:
        chunks.append(
            f"last agent run ({latest.status}, exit {latest.exit_code}): {latest.final_reply[:300]}"
        )
    state = read_state(state_path)
    if state:
        chunks.append("state:\n" + state)
    context_note = read_context(context_path)
    if context_note:
        chunks.append("context:\n" + context_note)
    chunks.append("operator request: " + user_msg)
    return "\n\n".join(chunks)


class AgentRunner:
    """Run one headless agent at a time; ack only when work is actually slow."""

    def __init__(
        self,
        memory: Memory,
        send_fn,
        *,
        command: tuple[str, ...] | None = None,
        cwd: Path | str | None = None,
        timeout: float = 240.0,
        ack_delay_s: float = 6.0,
        state_path: Path | str = DEFAULT_STATE,
        context_path: Path | str = DEFAULT_CONTEXT,
    ) -> None:
        self.memory = memory
        self.send_fn = send_fn
        self.command = tuple(command) if command is not None else default_agent_cmd()
        self.cwd = Path(cwd if cwd is not None else os.environ.get("WA_BRAIN_AGENT_CWD", "."))
        self.timeout = timeout
        self.ack_delay_s = ack_delay_s
        self.state_path = state_path
        self.context_path = context_path
        self._lock = threading.Lock()
        self._active: AgentJob | None = None
        self._proc: subprocess.Popen | None = None
        self._queue: list[AgentJob] = []
        self._cancel_id: int | None = None
        self._next_id = 1
        self._idle = threading.Event()
        self._idle.set()

    def is_busy(self) -> bool:
        with self._lock:
            return self._active is not None

    def active_job(self) -> dict[str, object] | None:
        with self._lock:
            job = self._active
        if job is None:
            return None
        return {"id": job.id, "user_msg": job.user_msg, "quoted": job.quoted}

    def submit(self, user_msg: str, *, quoted: str = "") -> SubmitResult:
        with self._lock:
            job = AgentJob(self._next_id, user_msg, quoted)
            self._next_id += 1
            busy = self._active is not None
            if busy:
                self._queue.append(job)
            else:
                self._active = job
                self._idle.clear()
        if busy:
            self._notify("finishing the last one first, queued this")
            return SubmitResult(job.id, True)
        self._spawn(job)
        return SubmitResult(job.id, False)

    def wait_for_idle(self, timeout: float | None = None) -> bool:
        return self._idle.wait(timeout)

    def cancel(self) -> str:
        with self._lock:
            proc = self._proc
            active = self._active
            if active is None:
                return "nothing running."
            # Mark cancellation before the process exists so a spawn that lands
            # after this call is still killed instead of running unattended.
            self._cancel_id = active.id
        if proc is None:
            return "stopped."
        _kill_group(proc, final=False)
        deadline = time.monotonic() + 2.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            _kill_group(proc, final=True)
        return "stopped."

    def _spawn(self, job: AgentJob) -> None:
        thread = threading.Thread(
            target=self._run, args=(job,), name=f"agent-{job.id}", daemon=True
        )
        thread.start()

    def _notify(self, text: str) -> None:
        try:
            self.send_fn(text)
        except (BridgeError, OSError) as exc:
            log.warning("agent send failed: %s", exc)

    def _run(self, job: AgentJob) -> None:
        started = time.monotonic()
        raw, code, status = "", -1, "failed"
        try:
            prompt = build_task_prompt(
                job.user_msg,
                memory=self.memory,
                quoted=job.quoted,
                state_path=self.state_path,
                context_path=self.context_path,
            )
            raw, code, status = self._execute(job, prompt)
        finally:
            self._finish(job, started, raw, code, status)

    def _is_cancelled(self, job_id: int) -> bool:
        with self._lock:
            return self._cancel_id == job_id

    def _finish(self, job: AgentJob, started: float, raw: str, code: int, status: str) -> None:
        cancelled = self._is_cancelled(job.id)
        if cancelled:
            status, code = "cancelled", -15
        reply = "stopped." if cancelled else extract_reply(raw)
        if not reply and status == "spawn_failed":
            reply = "agent could not start: check WA_BRAIN_AGENT_CMD."
        elif not reply and not cancelled:
            reply = f"agent finished with exit {code} but returned nothing usable."
        try:
            self.memory.record_tool_run(
                job.user_msg, raw, reply, code, time.monotonic() - started, status
            )
            # Server already saved "stopped." for a cancel; avoid a duplicate turn.
            if not cancelled:
                self.memory.add_message("assistant", reply)
        finally:
            if not cancelled:
                self._notify(reply)
            self._release(job)

    def _release(self, job: AgentJob) -> None:
        with self._lock:
            if self._cancel_id == job.id:
                self._cancel_id = None
            self._proc = None
            self._active = None
            nxt = self._queue.pop(0) if self._queue else None
            if nxt is not None:
                self._active = nxt
            else:
                self._idle.set()
        if nxt is not None:
            self._spawn(nxt)

    def _execute(self, job: AgentJob, prompt: str) -> tuple[str, int, str]:
        proc = self._start(job, prompt)
        if proc is None:
            return "", -1, "spawn_failed"
        deadline = time.monotonic() + self.timeout
        try:
            first = min(self.ack_delay_s, self.timeout)
            stdout, _ = proc.communicate(timeout=first)
        except subprocess.TimeoutExpired:
            if not self._is_cancelled(job.id):
                self._notify("on it")
            remaining = max(0.0, deadline - time.monotonic())
            try:
                stdout, _ = proc.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                _kill_group(proc, final=False)
                try:
                    stdout, _ = proc.communicate(timeout=2.0)
                except subprocess.TimeoutExpired:
                    _kill_group(proc, final=True)
                    stdout, _ = proc.communicate()
                return stdout or "", -1, "timeout"
        code = proc.returncode if proc.returncode is not None else -1
        return stdout or "", code, "ok" if code == 0 else "failed"

    def _start(self, job: AgentJob, prompt: str) -> subprocess.Popen | None:
        if not self.command:
            log.warning("agent spawn skipped: WA_BRAIN_AGENT_CMD is not configured")
            return None
        if self._is_cancelled(job.id):
            return None
        try:
            proc = subprocess.Popen(
                [*self.command, prompt],
                cwd=self.cwd,
                env=dict(os.environ),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as exc:
            log.warning("agent spawn failed: %s", exc)
            return None
        with self._lock:
            self._proc = proc
            cancelled = self._cancel_id == job.id
        if cancelled:
            _kill_group(proc, final=True)
        return proc


def _kill_group(proc: subprocess.Popen, *, final: bool) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL if final else signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError as exc:
        log.warning("cannot signal agent group: %s", exc)
