from __future__ import annotations

import re
from dataclasses import dataclass

# The only kinds allowed to reach WhatsApp. Everything else is noise.
ALLOWED_KINDS = frozenset(
    {"decision_now", "money_reply", "person_reply", "deadline_24h", "stale_check"}
)
URGENT_KINDS = frozenset({"money_reply", "person_reply", "deadline_24h"})

DEFAULT_COOLDOWN_S = 1800.0


@dataclass(frozen=True)
class GateDecision:
    status: str  # suppressed | paused | sent | batched
    allowed: bool
    urgent: bool


def evaluate(
    kind: str,
    *,
    ignored: bool = False,
    now: float,
    last_batch_ts: float | None,
    cooldown_s: float = DEFAULT_COOLDOWN_S,
) -> GateDecision:
    if kind not in ALLOWED_KINDS:
        return GateDecision("suppressed", False, False)
    if ignored:
        # An ignored item is silent forever: never nag, never re-ping.
        return GateDecision("paused", False, False)
    if kind in URGENT_KINDS:
        return GateDecision("sent", True, True)
    if last_batch_ts is not None and now - last_batch_ts < cooldown_s:
        return GateDecision("batched", False, False)
    return GateDecision("sent", True, False)


_APPROVE = re.compile(
    r"\b(approve|approved|go ahead|do it|send it|ship it|sounds good|let'?s do it|yes do it)\b",
    re.IGNORECASE,
)
_DECLINE = re.compile(
    r"\b(decline|declined|reject|don'?t send|do not send|skip it|not now|no thanks)\b",
    re.IGNORECASE,
)
_BARE = re.compile(r"^(yes|yeah|yea|yep|ok|okay|sure|no|nope|nah)$", re.IGNORECASE)
_NEGATIVE = frozenset({"no", "nope", "nah"})
_AFFIRMATIVE = frozenset({"yes", "yeah", "yea", "yep", "ok", "okay", "sure"})
_SEPARATOR = re.compile(r"[,;.]", re.IGNORECASE)
_WORD = re.compile(r"[a-z']+", re.IGNORECASE)


def approval_intent(text: str) -> str | None:
    """Resolve a clear yes/no only; ambiguous chatter must not change state."""
    stripped = text.strip()
    if not stripped or len(stripped) > 80:
        return None
    if _DECLINE.search(stripped):
        return "declined"
    if _APPROVE.search(stripped):
        return "approved"
    if _BARE.match(stripped):
        return "declined" if stripped.lower() in _NEGATIVE else "approved"
    # Mixed approval+question: "yea ok sure, btw wdym" still approves because the
    # leading clause is unambiguous, while the trailing question asks for detail.
    head = _SEPARATOR.split(stripped, maxsplit=1)[0].strip()
    words = _WORD.findall(head)
    if _SEPARATOR.search(stripped) and words and len(head) <= 24:
        if words[0].lower() in _AFFIRMATIVE:
            return "approved"
        if words[0].lower() in _NEGATIVE:
            return "declined"
    return None
