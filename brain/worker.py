from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence

from .gate import DEFAULT_COOLDOWN_S
from .memory import Memory, PendingItem
from .protocol import BridgeError, BridgeResult
from .sanitize import notification_line, sanitize_text

log = logging.getLogger("wa-agent-brain")

DEFAULT_TICK_S = 60.0
# Initial send failure, then three spaced retries before giving up cleanly.
RETRY_SCHEDULE = (10.0, 60.0, 300.0)


def batch_line(items: Sequence[PendingItem]) -> str:
    joined = "; ".join(item.summary.strip() for item in items if item.summary.strip())
    if len(items) == 1:
        return notification_line(items[0].kind, items[0].summary, items[0].detail)
    return sanitize_text(f"few things: {joined}", allow_detail=False, max_chars=240)


class Worker:
    """Flushes batched notifications and retries transient bridge failures.

    One thread owns this work so a send can never race a second flush and text
    the owner twice.
    """

    def __init__(
        self,
        memory: Memory,
        sender: Callable[[str], BridgeResult],
        *,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        tick_s: float = DEFAULT_TICK_S,
        retry_schedule: Sequence[float] = RETRY_SCHEDULE,
    ) -> None:
        self.memory = memory
        self.sender = sender
        self.cooldown_s = cooldown_s
        self.tick_s = tick_s
        self.retry_schedule = tuple(retry_schedule)

    def run(self, stop: threading.Event) -> None:
        try:
            recovered = self.recover_stale_sends(time.time())
            if recovered:
                log.warning("recovered %d notification(s) stranded in 'sending'", recovered)
        except sqlite3.Error as exc:
            log.exception("stranded send recovery failed: %s", exc)
        while not stop.wait(self.tick_s):
            try:
                self.tick()
            except (BridgeError, sqlite3.Error, OSError) as exc:
                log.exception("background flush failed: %s", exc)

    def recover_stale_sends(self, now: float) -> int:
        """Undo a flush that died before it could mark its rows 'sent'."""
        return self.memory.recover_stale_sending(now)

    def tick(self, now: float | None = None) -> None:
        moment = time.time() if now is None else now
        self.flush_batched(moment)
        self.retry_sends(moment)

    def _revert(self, items: Sequence[PendingItem]) -> None:
        # A row left in 'sending' would never be re-claimed by a later tick.
        for item in items:
            self.memory.update_pending_status(item.id, "batched")

    def flush_batched(self, now: float) -> bool:
        items = self.memory.claim_due_batched(now, self.cooldown_s)
        if not items:
            return False
        try:
            self.sender(batch_line(items))
        except BridgeError as exc:
            log.warning("batch flush failed: %s", exc)
            self._revert(items)
            return False
        except BaseException:
            # Includes shutdown/OS failures, which must not lose the queue.
            self._revert(items)
            raise
        for item in items:
            self.memory.update_pending_status(item.id, "sent")
        self.memory.set_meta("last_batch_ts", str(now))
        return True

    def retry_sends(self, now: float) -> None:
        for item in self.memory.due_retry_sends(now):
            line = notification_line(item.kind, item.summary, item.detail)
            try:
                self.sender(line)
            except BridgeError as exc:
                log.warning("retry send %s failed: %s", item.id, exc)
                attempts = item.attempts + 1
                if attempts >= len(self.retry_schedule):
                    self.memory.update_pending_status(item.id, "paused")
                    self.memory.add_suppressed(item.kind, item.summary, "bridge down after retries")
                    continue
                self.memory.schedule_retry(item.id, attempts, now + self.retry_schedule[attempts])
                continue
            self.memory.update_pending_status(item.id, "sent")
