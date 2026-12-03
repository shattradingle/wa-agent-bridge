from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class BridgeError(RuntimeError):
    pass


@dataclass(frozen=True)
class BridgeResult:
    id: str


@dataclass(frozen=True)
class InboundRequest:
    text: str
    wa_id: str
    timestamp: float
    quoted: str = ""
    audio_path: str = ""

    @classmethod
    def parse(cls, raw: bytes) -> InboundRequest:
        data = parse_object(raw)
        text = opt_str(data, "text")
        audio_path = opt_str(data, "audio_path")
        if not text and not audio_path:
            raise ValueError("text or audio_path required")
        return cls(
            text=text,
            wa_id=opt_str(data, "id") or opt_str(data, "wa_id"),
            timestamp=opt_float(data, "timestamp", time.time()),
            quoted=opt_str(data, "quoted")[:300],
            audio_path=audio_path,
        )


@dataclass(frozen=True)
class NotifyRequest:
    kind: str
    summary: str
    detail: str

    @classmethod
    def parse(cls, raw: bytes) -> NotifyRequest:
        data = parse_object(raw)
        return cls(
            kind=require_str(data, "kind"),
            summary=require_str(data, "summary"),
            detail=opt_str(data, "detail"),
        )


def parse_object(raw: bytes) -> dict[str, Any]:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid json") from exc
    if not isinstance(obj, dict):
        raise ValueError("json object required")
    return obj


def require_str(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    value = value.strip()
    if not value:
        raise ValueError(f"{key} required")
    return value


def opt_str(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value.strip()


def opt_float(data: dict[str, Any], key: str, default: float) -> float:
    value = data.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    return float(value)


def post_bridge(bridge_url: str, text: str, timeout: float = 15.0) -> BridgeResult:
    payload = json.dumps({"text": text}).encode("utf-8")
    req = Request(
        bridge_url.rstrip("/") + "/send",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(1 << 20)
    except HTTPError as exc:
        body = exc.read(500).decode("utf-8", "replace")
        raise BridgeError(f"bridge returned {exc.code}: {body}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise BridgeError(f"bridge request failed: {exc}") from exc
    try:
        obj = parse_object(raw)
    except ValueError as exc:
        raise BridgeError("bridge returned invalid json") from exc
    if obj.get("ok") is not True:
        raise BridgeError(f"bridge rejected send: {obj.get('error', 'unknown error')}")
    return BridgeResult(id=str(obj.get("id", "")))
