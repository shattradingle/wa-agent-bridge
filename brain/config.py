from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from .context import (
    DEFAULT_CONTEXT,
    DEFAULT_STATE,
    default_context_file,
    default_data_dir,
    default_state_file,
)
from .gate import DEFAULT_COOLDOWN_S
from .memory import DEFAULT_DB

DEFAULT_AUDIO_TMP = default_data_dir() / "tmp"
log = logging.getLogger("wa-agent-brain")


def parse_listen(addr: str, default_host: str, default_port: int) -> tuple[str, int]:
    raw = addr.strip()
    if not raw or ":" not in raw:
        return default_host, default_port
    host, _, port_str = raw.rpartition(":")
    try:
        return host or default_host, int(port_str)
    except ValueError:
        return default_host, default_port


def load_system_prompt() -> str:
    inline = os.environ.get("WA_BRAIN_SYSTEM_PROMPT", "").strip()
    if inline:
        return inline
    raw_path = os.environ.get("WA_BRAIN_SYSTEM_PROMPT_FILE", "").strip()
    if not raw_path:
        return ""
    path = Path(raw_path)
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        log.warning("could not read WA_BRAIN_SYSTEM_PROMPT_FILE %s: %s", path, exc)
        return ""


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8832
    db_path: Path = DEFAULT_DB
    state_path: Path = DEFAULT_STATE
    context_path: Path = DEFAULT_CONTEXT
    audio_tmp_dir: Path = DEFAULT_AUDIO_TMP
    bridge_url: str = "http://127.0.0.1:8831"
    system_prompt: str = ""
    cooldown_s: float = DEFAULT_COOLDOWN_S
    bridge_timeout_s: float = 15.0
    agent_timeout_s: float = 240.0
    agent_ack_delay_s: float = 6.0

    @classmethod
    def from_env(cls) -> Config:
        data_dir = default_data_dir()
        host, port = parse_listen(os.environ.get("WA_BRAIN_LISTEN", ""), "127.0.0.1", 8832)
        bridge_url = os.environ.get("WA_BRIDGE_URL")
        if not bridge_url:
            listen = os.environ.get("WA_BRIDGE_LISTEN", "127.0.0.1:8831")
            b_host, b_port = parse_listen(listen, "127.0.0.1", 8831)
            if b_host in {"0.0.0.0", "::"}:
                b_host = "127.0.0.1"
            bridge_url = f"http://{b_host}:{b_port}"
        return cls(
            host=host,
            port=port,
            db_path=data_dir / "chat.db",
            state_path=default_state_file(),
            context_path=default_context_file(),
            audio_tmp_dir=data_dir / "tmp",
            bridge_url=bridge_url,
            system_prompt=load_system_prompt(),
        )
