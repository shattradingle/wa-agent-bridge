from __future__ import annotations

import re

_DETAIL = re.compile(
    r"\b(wdym|what do you mean|explain|explanation|details?|why|show (?:me )?(?:the )?path)\b",
    re.IGNORECASE,
)
_FENCE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_FENCE_EDGE = re.compile(r"```[a-zA-Z0-9_+-]*")
_HEADER = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]*", re.MULTILINE)
_BOLD = re.compile(r"\*\*|__")
_TICK = re.compile(r"`")
_PATH = re.compile(
    r"(?<![\w])(?:/home|/data|/tmp|/etc|/usr|/var|/opt|/root|/mnt|/srv|~)/[^\s)\]},;]*"
)
_BULLET = re.compile(r"^[ \t]*[-*\u2022][ \t]+", re.MULTILINE)
_NUMBER = re.compile(r"^[ \t]*\d+[.)][ \t]+", re.MULTILINE)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_OPENER = re.compile(
    r"^\s*(?:as an ai\b|i'?d be happy to\b|i'?m happy to\b|certainly\b|sure thing\b|"
    r"absolutely\b|of course\b|great question\b|here'?s\b|here is\b|"
    r"hope this helps\b|let me know if\b)[\s,:]*",
    re.IGNORECASE,
)


def wants_detail(text: str) -> bool:
    return bool(_DETAIL.search(text))


def sanitize_text(text: str, *, allow_detail: bool = False, max_chars: int = 280) -> str:
    out = text.strip()
    if not out:
        return ""
    if not allow_detail:
        out = _FENCE_BLOCK.sub(" ", out)
        out = _FENCE_EDGE.sub("", out)
        out = _HEADER.sub("", out)
        out = _BOLD.sub("", out)
        out = _TICK.sub("", out)
        out = _LINK.sub(r"\1", out)
        out = _PATH.sub("", out)
        out = _BULLET.sub("", out)
        out = _NUMBER.sub("", out)
    out = re.sub(r"\s*[\u2014\u2013]\s*", ", ", out)
    out = re.sub(r"\s*;\s*", ", ", out)
    out = _OPENER.sub("", out)
    if allow_detail:
        out = re.sub(r"[ \t]+", " ", out)
        out = re.sub(r"\n{3,}", "\n\n", out)
        return out.strip()
    out = out.lower()
    out = re.sub(r"[ \t]+", " ", out)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    out = " ".join(lines)
    out = re.sub(r"\s*,\s*,+", ", ", out)
    out = re.sub(r"\s+", " ", out).strip(" ,-")
    return _shorten(out, max_chars)


def notification_line(kind: str, summary: str, detail: str = "") -> str:
    del kind  # the kind is routing metadata; the line should read like a person
    text = summary.strip()
    if detail.strip():
        text = f"{text}. {detail.strip()}"
    return sanitize_text(text, allow_detail=False, max_chars=240).replace("\n", " ")


def _shorten(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    for sep in (". ", "! ", "? "):
        index = cut.rfind(sep)
        if index >= max_chars // 2:
            return cut[: index + 1]
    index = cut.rfind(" ")
    return cut[:index] if index > 0 else cut
