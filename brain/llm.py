from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import load_system_prompt
from .sanitize import sanitize_text

DEFAULT_LLM_URL = "http://127.0.0.1:11434/v1"
DEFAULT_MODEL = "local-model"
ROLE_BY_MODE = {"casual": "fast", "advisor": "verify"}
DEFAULT_TIMEOUT_S = 90.0
log = logging.getLogger("wa-agent-brain")

_ADVICE = re.compile(
    r"\b(should i|should we|should you|which|vs\.?|versus|worth it|advice|decide|decision|"
    r"what do you think|better|best|compare|recommend|pros and cons|trade-?off|"
    r"help me choose|is it worth|would you|reckon)\b",
    re.IGNORECASE,
)

_GROUNDING_RULES = (
    " Only rely on the provided context, and never invent or bluff about projects, tools, "
    "files, or facts; if something is missing, say it is not loaded right now. "
    "Use indexed context hits when present instead of guessing."
)
_CASUAL_SYSTEM = (
    "You are a concise assistant replying over WhatsApp. Answer in one or two short "
    "plain-text sentences suited for mobile chat. Avoid markdown formatting, headings, "
    "bullet lists, and preamble, and answer directly without narrating the prompt."
    + _GROUNDING_RULES
)
_ADVISOR_SYSTEM = (
    "You are a concise technical advisor replying over WhatsApp. Give a direct recommendation "
    "in two or three short plain-text sentences suited for mobile chat. Avoid markdown "
    "formatting, headings, bullet lists, and preamble, and answer directly without narrating "
    "the prompt." + _GROUNDING_RULES
)


class LLMError(RuntimeError):
    pass


@dataclass(frozen=True)
class PromptContext:
    turns: tuple[tuple[str, str], ...] = ()
    pending: tuple[str, ...] = ()
    state: str = ""
    context_note: str = ""
    quoted: str = ""
    context_hits: str = ""
    tool_run: str = ""


def detect_mode(text: str) -> str:
    return "advisor" if _ADVICE.search(text) else "casual"


def build_system_prompt(mode: str, *, override: str | None = None) -> str:
    if mode not in ROLE_BY_MODE:
        raise ValueError(f"unknown mode: {mode}")
    custom = load_system_prompt() if override is None else override.strip()
    if custom:
        return custom
    return _ADVISOR_SYSTEM if mode == "advisor" else _CASUAL_SYSTEM


def build_prompt(text: str, context: PromptContext) -> str:
    chunks: list[str] = []
    if context.turns:
        labels = {"user": "operator", "assistant": "assistant"}
        lines = [f"{labels.get(role, role)}: {body[:500]}" for role, body in context.turns]
        chunks.append("chat:\n" + "\n".join(lines))
    if context.quoted:
        chunks.append("replying to: " + context.quoted[:300])
    if context.pending:
        chunks.append("pending:\n" + "\n".join(f"- {item}" for item in context.pending))
    if context.context_hits:
        chunks.append("indexed context hits:\n" + context.context_hits)
    if context.tool_run:
        chunks.append("last tool run (real trace):\n" + context.tool_run)
    if context.state:
        chunks.append("state:\n" + context.state)
    if context.context_note:
        chunks.append("context:\n" + context.context_note)
    chunks.append("operator text: " + text)
    return "\n\n".join(chunks)[:8000]


def _model_for_role(role: str) -> str:
    if role == "verify":
        return (
            os.environ.get("WA_BRAIN_LLM_VERIFY_MODEL")
            or os.environ.get("WA_BRAIN_LLM_MODEL")
            or DEFAULT_MODEL
        )
    return (
        os.environ.get("WA_BRAIN_LLM_FAST_MODEL")
        or os.environ.get("WA_BRAIN_LLM_MODEL")
        or DEFAULT_MODEL
    )


def _endpoint(llm_url: str) -> str:
    base = llm_url.strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def call_role(
    role: str,
    system: str,
    prompt: str,
    *,
    llm_url: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    opener=urlopen,
) -> str:
    resolved_url = (
        os.environ.get("WA_BRAIN_LLM_URL", DEFAULT_LLM_URL) if llm_url is None else llm_url
    )
    if not resolved_url.strip():
        raise LLMError("WA_BRAIN_LLM_URL is not configured")
    payload = json.dumps(
        {
            "model": _model_for_role(role),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": 400,
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    api_key = os.environ.get("WA_BRAIN_LLM_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(_endpoint(resolved_url), data=payload, headers=headers, method="POST")
    try:
        with opener(req, timeout=timeout) as resp:
            raw = resp.read(1 << 20)
    except HTTPError as exc:
        body = exc.read(300).decode("utf-8", "replace")
        raise LLMError(f"llm returned {exc.code}: {body}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise LLMError(f"llm request failed: {exc}") from exc
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError("llm returned invalid json") from exc
    try:
        content = obj["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMError("llm returned unexpected response shape") from exc
    if not isinstance(content, str) or not content.strip():
        raise LLMError("llm returned an empty reply")
    return content.strip()


_META = re.compile(
    r"^\s*(we need|need (?:to )?(?:answer|reply|respond|likely)|output only|"
    r"the user|final answer|assistant:|i will respond)|"
    r"\b(respond to (?:the )?user|short plain-text sentences|"
    r"without narrating (?:the )?prompt|plain text\. no markdown)\b",
    re.IGNORECASE,
)


def looks_like_meta(text: str) -> bool:
    """Fast models sometimes narrate the task instead of doing it."""
    return bool(_META.search(text))


def generate_reply(
    text: str,
    context: PromptContext,
    *,
    allow_detail: bool = False,
    system_prompt: str | None = None,
    llm_url: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    opener=urlopen,
    attempts: int = 3,
) -> str:
    mode = detect_mode(text)
    system = build_system_prompt(mode, override=system_prompt)
    prompt = build_prompt(text, context)
    for _ in range(max(1, attempts)):
        raw = call_role(
            ROLE_BY_MODE[mode],
            system,
            prompt,
            llm_url=llm_url,
            timeout=timeout,
            opener=opener,
        )
        if not looks_like_meta(raw):
            return sanitize_text(raw, allow_detail=allow_detail)
    raise LLMError("llm kept describing the task instead of replying")
