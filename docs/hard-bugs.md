# Hard Bugs & Invariants

Three real-world failure modes shaped the design of `wa-agent-bridge`. None of them show up in a happy-path localhost smoke test.

## 1. WhatsApp LID Self-Chat Addressing

Modern WhatsApp accounts use Linked Identity (`@lid`) JIDs alongside phone-number JIDs (`@s.whatsapp.net`). On linked devices, a user texting their own **"Message Yourself"** chat can arrive with `evt.Info.Chat` addressed to `OwnLID` rather than `OwnJID` (or vice versa), and the store's `LID` field may not even be populated until the `Connected` event fires after initial pairing or reconnect.

If the inbound filter only checks `chat == ownJID`, self-chat messages silently vanish. Conversely, blindly accepting any `@lid` chat would leak third-party messages into the agent.

**Fix (`bridge/filter.go`, `bridge/main.go`):**
- Track both `OwnJID` and `OwnLID` (normalized with `.ToNonAD()`), refreshing both on `events.Connected` and QR pairing `success`.
- Accept `chat == ownJID || (!ownLID.IsEmpty() && chat == ownLID)` while still rejecting `IsGroup`, foreign JIDs, and foreign LIDs (`TestShouldHandleLIDSelfChat`).

## 2. `sentids` Echo-Loop Prevention

When the bridge sends a reply into the user's self-chat, WhatsApp delivers that outbound message back to the bridge as an inbound `events.Message` event from the self-chat JID. Without an echo guard, the bridge forwards its own reply back to the brain, which replies to itself in an infinite loop.

Recording the message ID *after* `SendMessage` returns is also racy: WhatsApp's WebSocket echo can arrive on the event goroutine before `SendMessage` finishes returning to the caller. Furthermore, an in-memory map alone loses state across process restarts when offline/reconnect replays arrive.

**Fix (`bridge/sender.go`, `bridge/sentids.go`):**
- `wameowSender.SendText` generates the WhatsApp message ID up front via `cli.GenerateMessageID()` and records it in `SentIDs.Add(id)` **before** calling `cli.SendMessage` with `whatsmeow.SendRequestExtra{ID: ...}`.
- `SentIDs` persists IDs in SQLite (`sent_ids` table inside `wa_session.db`) with a 24-hour retention window (`pruneLoop`), so restarts do not re-trigger replies on recent echoes (`TestSentIDsEchoGuard`, `TestSentIDsPersistAndPrune`).

## 3. Process-Group Kill on Job Cancel

Agent tasks run arbitrary child subprocesses (compilers, test runners, shell pipelines) via `WA_BRAIN_AGENT_CMD`. Calling `proc.terminate()` on the `Popen` wrapper only signals the parent shell/wrapper PID—orphaned grandchildren keep running in the background, holding files/ports and burning compute after the user texted `stop`.

There is also a spawn race: if the user sends `stop` right as `AgentRunner._start` is launching the subprocess, `self._proc` may still be `None` when `cancel()` runs.

**Fix (`brain/agent.py`):**
- Spawn every agent job with `start_new_session=True` so it leads its own OS process group.
- `AgentRunner.cancel()` marks `self._cancel_id = active.id` under `self._lock` *before* checking `self._proc`; if `_start()` observes `_cancel_id == job.id` immediately after `Popen`, it immediately kills the new process group.
- `_kill_group()` calls `os.killpg(proc.pid, signal.SIGTERM)`, waits up to 2s, and escalates to `signal.SIGKILL` (`test_cancel_kills_process_group_and_records_run`).
