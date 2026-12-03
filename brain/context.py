from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .memory import ToolRun


def default_data_dir() -> Path:
    return Path(os.environ.get("WA_BRIDGE_DATA_DIR", "./data"))


def default_state_file() -> Path:
    return Path(os.environ.get("WA_BRAIN_STATE_FILE", "./STATE.md"))


def default_context_file() -> Path:
    env = os.environ.get("WA_BRAIN_CONTEXT_FILE")
    if env:
        return Path(env)
    return default_data_dir() / "context.md"


DEFAULT_STATE = default_state_file()
DEFAULT_CONTEXT = default_context_file()
log = logging.getLogger("wa-agent-brain")


def read_state(path: Path | str = DEFAULT_STATE, lines: int = 45) -> str:
    source = Path(path)
    if not source.exists():
        return ""
    return "\n".join(source.read_text(encoding="utf-8").splitlines()[:lines])


def read_context(path: Path | str = DEFAULT_CONTEXT, max_chars: int = 2000) -> str:
    source = Path(path)
    if not source.exists():
        return ""
    return source.read_text(encoding="utf-8")[:max_chars]


def tool_run_trace(run: ToolRun | None, *, max_chars: int = 800) -> str:
    """Explain a real run to the model; follow-up questions must not invent commands."""
    if run is None:
        return ""
    body = " ".join(run.raw_output.split())[: max_chars - 200]
    text = (
        f"last agent run for: {run.user_msg[:200]}\n"
        f"status: {run.status} exit: {run.exit_code} duration_s: {run.duration_s:.1f}\n"
        f"reply sent: {run.final_reply[:300]}\n"
        f"observed output: {body}"
    )
    return text[:max_chars]


_STOPWORDS = frozenset(
    "a an and are as at be by do for from how i if in is it me my of on or "
    "the then this to was what when where who why with you your "
    # Texting filler hides the one word that names the project.
    "tt stuff tryna like just wanna gonna kinda sorta really actually basically "
    "some thing things doing".split()
)


@dataclass(frozen=True)
class ContextHit:
    title: str
    layer: str
    snippet: str


def meaningful_words(query: str) -> list[str]:
    return [w for w in query.lower().split() if w not in _STOPWORDS and len(w) >= 2]


def _title_of(path: str) -> str:
    source = Path(path)
    stem = source.stem.replace("_", " ")
    parent = source.parent.name
    # The folder is the project name; the stem alone is often just "SYSTEM".
    return f"{parent} {stem}" if parent not in {"", ".", "/"} else stem


def search_context(
    query: str,
    *,
    search_bin: str | None = None,
    timeout: float = 1.5,
    limit: int = 3,
    max_chars: int = 450,
    runner=subprocess.run,
) -> str:
    """Ground the brain in an optional external FTS index with one cheap query.

    Disabled unless WA_BRAIN_SEARCH_BIN (or search_bin) is configured. A missing
    or slow index must never stall a reply, so every expected failure returns ""
    instead of raising; only >=3 meaningful words are worth the call.
    """
    bin_path = os.environ.get("WA_BRAIN_SEARCH_BIN", "") if search_bin is None else search_bin
    if not bin_path or len(meaningful_words(query)) < 3:
        return ""
    cleaned = " ".join(meaningful_words(query))
    try:
        proc = runner(
            [bin_path, "--json", cleaned],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("context lookup skipped: %s", exc)
        return ""
    if proc.returncode != 0:
        log.debug("context lookup exit %s", proc.returncode)
        return ""
    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ""
    if not isinstance(raw, list):
        return ""
    hits: list[ContextHit] = []
    for row in raw[:limit]:
        if not isinstance(row, dict):
            continue
        path = row.get("path")
        snippet = row.get("snippet")
        if not isinstance(path, str) or not isinstance(snippet, str):
            continue
        hits.append(
            ContextHit(
                title=_title_of(path),
                layer=str(row.get("layer", "")),
                snippet=" ".join(snippet.split())[:140],
            )
        )
    lines: list[str] = []
    total = 0
    for hit in hits:
        line = f"- {hit.title} ({hit.layer}): {hit.snippet}"
        if total + len(line) + 1 > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)
