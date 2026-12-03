from __future__ import annotations

import re

# A live job only listens for a terse stop command; "stop by the shop later" is
# ordinary chat and must not kill work.
_CANCEL = re.compile(
    r"^\s*(?:stop|stop it|cancel|cancel it|abort|abort it|kill it|"
    r"nevermind stop|never ?mind stop|nvm stop)\s*[.!]*\s*$",
    re.IGNORECASE,
)
_WDYM = re.compile(r"^\s*(?:wdym|what do you mean)\s*[?!.]*\s*$", re.IGNORECASE)

_ACTION = re.compile(
    r"\b(?:look ?up|check|inspect|run|execute|fix|build|edit|create|write|delete|"
    r"archive|install|restart|search|scrape|download|remind|summari[sz]e|"
    r"update|change|rename|move|open|read|count|find|list|show|send|draft|"
    r"debug|test|deploy|compile|patch|refactor|grep|tail|monitor|measure)\b",
    re.IGNORECASE,
)
_TOOL = re.compile(
    r"\b(?:email|gmail|inbox|otp|code|phone|reddit|notes|docs|"
    r"repo|git|files?|folders?|service|systemd|port|logs?|test|tests|web|url|"
    r"http|weather|price|deadline|due|cron|timer|state\.md|"
    r"script|bug|error|crash|server|calendar|docker|container)\b",
    re.IGNORECASE,
)
# Live-data and machine-state phrases name work without an imperative verb.
_LIVE = re.compile(
    r"\b(?:what'?s|whats|how many|how much|is there|are there|did (?:i|it|the)|"
    r"has (?:it|the)|any (?:new|unread|failing)|latest|current|right now|"
    r"on my (?:phone|machine|system)|my (?:inbox|email|logs|todos))\b",
    re.IGNORECASE,
)
_CHAT = re.compile(
    r"^\s*(?:(?:yo+|sup|hey|hi|hello)\s+)?(?:what'?s up|whats up|wyd|hru|there)"
    r"\s*[.!?]*\s*$|"
    r"^\s*(?:yo+|sup|hey|hi|hello|ok(?:ay)?|k|yea|yeah|yep|nah|nope|lol|"
    r"lmao|bet|thanks|ty|cheers|nice|cool|what'?s up|whats up|wyd|hru|"
    r"good morning|gm|gn|good night|congrats)\s*[.!?]*\s*$",
    re.IGNORECASE,
)


def classify_route(text: str, *, has_active_job: bool = False) -> str:
    """Pick the cheapest path that can honestly answer the message.

    Cancel wins over everything while a job runs: a kill command must never
    start a second agent. Explicit prefixes win over content so the owner can
    always force a path when the regexes guess wrong.
    """
    stripped = text.strip()
    if not stripped:
        return "chat"
    lowered = stripped.lower()
    if lowered.startswith(("! ", "run ", "agent ")):
        return "agent"
    if lowered.startswith("chat "):
        return "chat"
    if has_active_job and _CANCEL.match(stripped):
        return "cancel"
    if _WDYM.match(stripped):
        return "chat"
    if _CHAT.match(stripped):
        return "chat"
    if _ACTION.search(stripped) or _TOOL.search(stripped) or _LIVE.search(stripped):
        return "agent"
    return "chat"
