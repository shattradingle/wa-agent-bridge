from __future__ import annotations

import time
from pathlib import Path

import pytest

from brain.memory import Memory
from brain.protocol import BridgeError, BridgeResult
from brain.worker import Worker, batch_line


class SwitchSender:
    def __init__(self) -> None:
        self.fail = False
        self.texts: list[str] = []

    def __call__(self, text: str) -> BridgeResult:
        if self.fail:
            raise BridgeError("bridge down")
        self.texts.append(text)
        return BridgeResult(f"id-{len(self.texts)}")


class _Boom:
    """Sender that fails the way a socket/disk error does, not via BridgeError."""

    def __call__(self, text: str) -> BridgeResult:
        raise OSError(f"write failed: {text}")


def _memory(tmp_path: Path) -> Memory:
    return Memory(tmp_path / "chat.db")


def test_flush_sends_due_batched_items_once(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    sender = SwitchSender()
    worker = Worker(memory, sender, cooldown_s=1800)
    try:
        memory.add_pending("decision_now", "pick a uni", "", "batched")
        memory.add_pending("stale_check", "old thread", "", "batched")
        base = time.time()
        # Not yet due.
        assert worker.flush_batched(now=base) is False
        assert sender.texts == []
        # Cooldown long expired: both collapse into one text.
        assert worker.flush_batched(now=base + 1801) is True
        assert len(sender.texts) == 1
        assert "pick a uni" in sender.texts[0] and "old thread" in sender.texts[0]
        assert {item.status for item in memory.list_pending()} == {"sent"}
        # A second tick must not double-text.
        assert worker.flush_batched(now=base + 1802) is False
        assert len(sender.texts) == 1
    finally:
        memory.close()


def test_flush_failure_reverts_items_to_batched(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    sender = SwitchSender()
    sender.fail = True
    worker = Worker(memory, sender, cooldown_s=1800)
    try:
        memory.add_pending("decision_now", "pick a uni", "", "batched")
        base = time.time()
        assert worker.flush_batched(now=base + 1801) is False
        assert memory.list_pending()[0].status == "batched"
        sender.fail = False
        assert worker.flush_batched(now=base + 1802) is True
        assert memory.list_pending()[0].status == "sent"
    finally:
        memory.close()


def test_retry_send_succeeds_later(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    sender = SwitchSender()
    worker = Worker(memory, sender, retry_schedule=(10, 60))
    try:
        item_id = memory.add_pending(
            "money_reply", "invoice paid", "", "retry_send", next_attempt=1000.0
        )
        sender.fail = True
        worker.retry_sends(now=1000.0)
        item = memory.list_pending()[0]
        assert item.status == "retry_send" and item.attempts == 1
        assert item.next_attempt == 1060.0
        # Not due yet.
        worker.retry_sends(now=1059.0)
        assert sender.texts == []
        sender.fail = False
        worker.retry_sends(now=1060.0)
        assert memory.list_pending()[0].id == item_id
        assert memory.list_pending()[0].status == "sent"
        assert len(sender.texts) == 1
    finally:
        memory.close()


def test_retry_pauses_after_schedule_exhausted(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    sender = SwitchSender()
    sender.fail = True
    worker = Worker(memory, sender, retry_schedule=(10, 60))
    try:
        item_id = memory.add_pending(
            "deadline_24h", "submit tomorrow", "", "retry_send", next_attempt=1000.0
        )
        worker.retry_sends(now=1000.0)
        worker.retry_sends(now=1060.0)
        worker.retry_sends(now=1120.0)
        item = memory.list_pending()[0]
        assert item.id == item_id
        assert item.status == "paused"
        assert any(e.kind == "deadline_24h" for e in memory.list_suppressed())
    finally:
        memory.close()


def test_crash_mid_flush_is_recovered_on_restart(tmp_path: Path) -> None:
    # A crash between claiming 'batched' rows and marking them 'sent' leaves the
    # rows in 'sending', a status no tick ever claims again.
    db_path = tmp_path / "chat.db"
    memory = _memory(tmp_path)
    base = time.time()
    memory.add_pending("decision_now", "pick a uni", "", "batched")
    memory.claim_due_batched(now=base + 1801, cooldown_s=1800)
    assert memory.list_pending()[0].status == "sending"
    memory.close()

    restarted = Memory(db_path)
    sender = SwitchSender()
    worker = Worker(restarted, sender, cooldown_s=1800)
    try:
        assert worker.recover_stale_sends(now=base + 1900) == 1
        assert worker.flush_batched(now=base + 1900) is True
        assert len(sender.texts) == 1 and "pick a uni" in sender.texts[0]
        assert restarted.list_pending()[0].status == "sent"
    finally:
        restarted.close()


def test_unexpected_send_error_does_not_strand_items(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    worker = Worker(memory, _Boom(), cooldown_s=1800)
    base = time.time()
    try:
        memory.add_pending("decision_now", "pick a uni", "", "batched")
        with pytest.raises(OSError):
            worker.flush_batched(now=base + 1801)
        assert memory.list_pending()[0].status == "batched"
    finally:
        memory.close()


def test_batch_line_single_and_long(tmp_path: Path) -> None:
    memory = _memory(tmp_path)
    try:
        first = memory.add_pending("decision_now", "pick a uni", "", "batched")
        items = [i for i in memory.list_pending() if i.id == first]
        assert batch_line(items) == "pick a uni"
        many = memory.list_pending()
        line = batch_line(many + many + many)
        assert len(line) <= 240
        assert line.startswith("few things:")
    finally:
        memory.close()
