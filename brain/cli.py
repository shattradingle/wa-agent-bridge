from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def bridge_url() -> str:
    explicit = os.environ.get("WA_BRIDGE_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    listen = os.environ.get("WA_BRIDGE_LISTEN", "127.0.0.1:8831").strip()
    if listen.startswith("0.0.0.0:"):
        listen = "127.0.0.1:" + listen.split(":", 1)[1]
    return f"http://{listen}".rstrip("/")


def brain_url() -> str:
    return os.environ.get("WA_BRAIN_URL", "http://127.0.0.1:8832").strip().rstrip("/")


class CliError(RuntimeError):
    pass


@dataclass(frozen=True)
class RunView:
    id: int
    status: str
    user_msg: str
    final_reply: str
    duration_s: float


def parse_jobs(data: dict[str, Any]) -> tuple[dict[str, Any] | None, list[RunView]]:
    active = data.get("active")
    if active is not None and not isinstance(active, dict):
        raise CliError("jobs.active is not an object")
    recent = data.get("recent")
    if not isinstance(recent, list):
        raise CliError("jobs.recent is not a list")
    runs: list[RunView] = []
    for row in recent:
        if not isinstance(row, dict):
            raise CliError("jobs.recent has a non-object entry")
        try:
            runs.append(
                RunView(
                    id=int(row["id"]),
                    status=str(row["status"]),
                    user_msg=str(row["user_msg"]),
                    final_reply=str(row["final_reply"]),
                    duration_s=float(row["duration_s"]),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise CliError(f"malformed jobs.recent entry: {exc}") from exc
    return active, runs


def _read_json(raw: bytes) -> dict[str, Any]:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CliError("server returned invalid json") from exc
    if not isinstance(obj, dict):
        raise CliError("server returned a non-object json value")
    return obj


def get_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    try:
        with urlopen(url, timeout=timeout) as resp:
            return _read_json(resp.read(1 << 20))
    except (URLError, TimeoutError, OSError) as exc:
        raise CliError(f"{url}: {exc}") from exc


def post_json(url: str, payload: dict[str, Any], timeout: float = 120.0) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return _read_json(resp.read(1 << 20))
    except HTTPError as exc:
        try:
            return _read_json(exc.read(1 << 20))
        except CliError:
            raise CliError(f"{url}: HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise CliError(f"{url}: {exc}") from exc


def cmd_status() -> int:
    bridge = get_json(bridge_url() + "/health")
    print(
        "bridge: connected={connected} paired={paired} jid={jid} uptime={uptime_s}s".format(
            connected=bridge.get("connected"),
            paired=bridge.get("paired"),
            jid=bridge.get("jid") or "-",
            uptime_s=bridge.get("uptime_s"),
        )
    )
    brain = get_json(brain_url() + "/health")
    print(f"brain: ok={brain.get('ok')} uptime={brain.get('uptime_s')}s db={brain.get('db')}")
    return 0


def cmd_qr() -> int:
    data = get_json(bridge_url() + "/qr")
    if data.get("paired"):
        print("paired: whatsapp is linked")
        return 0
    code = data.get("qr")
    if code:
        print("scan in whatsapp > linked devices:")
        print(data.get("ascii") or code)
        print(f"updated_at={data.get('updated_at')}")
    else:
        print("no qr yet, bridge is still connecting")
    print(f"png: {data.get('qr_png', '')}")
    return 0


def cmd_send(text: str) -> int:
    data = post_json(bridge_url() + "/send", {"text": text}, timeout=30.0)
    if not data.get("ok"):
        print(f"error: {data.get('error')}", file=sys.stderr)
        return 1
    print(f"sent id={data.get('id') or '-'}")
    return 0


def cmd_notify(kind: str, summary: str, detail: str) -> int:
    payload = {"kind": kind, "summary": summary, "detail": detail}
    data = post_json(brain_url() + "/notify", payload)
    print(f"status={data.get('status')} sent={data.get('sent')} id={data.get('id') or '-'}")
    if data.get("error"):
        print(f"error: {data['error']}")
        return 1
    return 0


def cmd_test_reply(text: str) -> int:
    payload = {"id": f"cli-{int(time.time())}", "text": text, "timestamp": time.time()}
    data = post_json(brain_url() + "/inbound", payload, timeout=180.0)
    if not data.get("ok"):
        print(f"error: {data.get('error')}")
        return 1
    print(data.get("reply"))
    return 0


def cmd_jobs() -> int:
    active, runs = parse_jobs(get_json(brain_url() + "/jobs"))
    if active:
        print(f"active: #{active.get('id')} {active.get('user_msg')}")
    else:
        print("active: none")
    for run in runs:
        print(f"#{run.id} {run.status} {run.duration_s:.1f}s {run.user_msg[:50]}")
        print(f"  -> {run.final_reply[:160]}")
    return 0


def cmd_test_agent(task: str) -> int:
    from .agent import AgentRunner
    from .memory import Memory

    memory = Memory()
    try:
        runner = AgentRunner(memory, lambda _text: None, timeout=300.0)
        runner.submit(task)
        if not runner.wait_for_idle(300.0):
            raise CliError("agent did not finish within 300s")
        run = memory.latest_tool_run()
        if run is None:
            raise CliError("agent finished without recording a run")
        print(run.final_reply)
        return 0 if run.status == "ok" else 1
    finally:
        memory.close()


def cmd_serve() -> int:
    from .server import main as serve_main

    serve_main()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wa-agent-bridge", description="WhatsApp self-chat agent bridge CLI"
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="bridge and brain health")
    sub.add_parser("qr", help="pairing qr status and ascii")
    send = sub.add_parser("send", help="send one self-chat message via bridge")
    send.add_argument("message")
    notify = sub.add_parser("notify", help="send one gated notification")
    notify.add_argument("--kind", required=True)
    notify.add_argument("--summary", required=True)
    notify.add_argument("--detail", default="")
    reply = sub.add_parser("test-reply", help="ask the brain without whatsapp")
    reply.add_argument("message")
    sub.add_parser("jobs", help="active and recent agent runs")
    agent = sub.add_parser("test-agent", help="run one real agent task and wait")
    agent.add_argument("task")
    sub.add_parser("serve", help="run the brain HTTP server")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "qr":
            return cmd_qr()
        if args.command == "send":
            return cmd_send(args.message)
        if args.command == "notify":
            return cmd_notify(args.kind, args.summary, args.detail)
        if args.command == "test-reply":
            return cmd_test_reply(args.message)
        if args.command == "jobs":
            return cmd_jobs()
        if args.command == "test-agent":
            return cmd_test_agent(args.task)
        if args.command == "serve":
            return cmd_serve()
        return cmd_status()
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
