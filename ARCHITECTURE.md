# Architecture — `wa-agent-bridge`

WhatsApp self-chat bridge (Go + `whatsmeow`) paired with a gated reply and headless-agent brain (Python stdlib).

## Verification
- **Go bridge**: `(cd bridge && go vet ./... && go test ./...)`
- **Python brain**: `PYTHONPATH=. python3 -m pytest -q`
- **Lint**: `ruff check brain` (`pyproject.toml` `E,F,I,UP`, line-length 100)

## Services & State
- **Bridge** (`WA_BRIDGE_LISTEN`, default `127.0.0.1:8831`): `/health`, `/qr`, `/send` — Go `whatsmeow` client; session DB and `sent_ids` in `$WA_BRIDGE_DATA_DIR/wa_session.db`, QR code in `$WA_BRIDGE_DATA_DIR/qr.png`.
- **Brain** (`WA_BRAIN_LISTEN`, default `127.0.0.1:8832`): `/health`, `/inbound`, `/notify`, `/pending`, `/suppressed`, `/jobs` — Python HTTP server (`brain/server.py`); state DB in `$WA_BRIDGE_DATA_DIR/chat.db`.
- **CLI**: `bin/wa-agent-bridge` (`brain/cli.py`).

## Key Modules
- `bridge/` — `main.go`, `app.go`, `api.go`, `filter.go` (strict self-chat / LID filter), `sender.go`, `sentids.go` (anti-echo loop), `qrstate.go`, `brainclient.go`.
- `brain/` — `server.py`, `router.py`, `gate.py`, `agent.py` (async subprocess runner), `llm.py` (OpenAI-compatible `/v1/chat/completions`), `stt.py` (voice-note transcription via Whisper HTTP + ffmpeg), `context.py`, `memory.py`, `sanitize.py`, `worker.py`, `protocol.py`.
- `protocol/` — `schema.json` and `fixtures.json` shared by Go (`bridge/contract_test.go`) and Python (`brain/tests/test_contract.py`).

## Invariants
- **Self-chat only**: `bridge/filter.go` drops non-self chats (accepting matched LID self-chats) and `sentids.go` prevents self-reply echo loops.
- **No bluffing**: `brain/llm.py` and `brain/agent.py` system prompts forbid fabricated tool or context claims.
- **Cross-language wire contract**: always run both `go test ./...` and `pytest` when changing `bridge/brainclient.go`, `bridge/api.go`, or `brain/protocol.py`. See [docs/hard-bugs.md](docs/hard-bugs.md).
