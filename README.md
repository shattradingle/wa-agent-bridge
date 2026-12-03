# wa-agent-bridge

A self-hosted WhatsApp **Message Yourself** bridge in Go (`whatsmeow`) paired with a gated Python stdlib reply, notification, and headless-agent brain.

- **Strict self-chat isolation**: only your own WhatsApp self-chat (`@s.whatsapp.net` or `@lid`) reaches the brain; friends, groups, broadcasts, and echoes are dropped before leaving Go.
- **Zero-dependency Python brain**: stdlib HTTP server, SQLite WAL persistence, OpenAI-compatible chat completions, optional voice-note transcription, and single-lane process-group agent execution.
- **Cross-language wire contract**: shared JSON Schema and test fixtures (`protocol/schema.json`, `protocol/fixtures.json`) verified in both `go test` and `pytest`.

## Architecture

```
  WhatsApp ("Message Yourself")
        │               ▲
        ▼               │ SendText (pre-recorded in sent_ids)
┌───────────────────────────────┐
│   Go Bridge (:8831)           │  GET  /health, /qr
│   whatsmeow + filter + sentids│  POST /send
└───────┬───────────────▲───────┘
        │               │
        │ POST /inbound │ POST /send
        ▼               │
┌───────────────────────────────┐
│   Python Brain (:8832)        │  GET  /health, /pending, /suppressed, /jobs
│   router ─┬─► LLM (/v1/chat)  │  POST /inbound, /notify
│           ├─► AgentRunner     │  (process-group isolated, ack on slow jobs)
│           └─► Gate + Worker   │  (5 allowed notify kinds, cooldown batching)
└───────────────────────────────┘
```

See [docs/hard-bugs.md](docs/hard-bugs.md) for deep dives on WhatsApp LID self-chat addressing, `sentids` echo-loop prevention, and process-group cancellation.

## Quickstart

### Option 1: Docker Compose

```bash
# Optional: point the brain at an OpenAI-compatible endpoint (Ollama, vLLM, etc.)
export WA_BRAIN_LLM_URL=http://host.docker.internal:11434/v1
export WA_BRAIN_LLM_MODEL=llama3.2

docker compose up --build -d
```

Scan the pairing QR code:

```bash
./bin/wa-agent-bridge qr
./bin/wa-agent-bridge status
```

### Option 2: Local (Go + Python 3.11+)

Terminal 1 — build and run the Go bridge:

```bash
cd bridge
go build -o wa-agent-bridge .
WA_BRIDGE_DATA_DIR=../data ./wa-agent-bridge
```

Terminal 2 — start the Python brain:

```bash
WA_BRIDGE_DATA_DIR=./data \
WA_BRAIN_LLM_URL=http://127.0.0.1:11434/v1 \
./bin/wa-agent-bridge serve
```

Terminal 3 — pair & interact:

```bash
./bin/wa-agent-bridge qr
./bin/wa-agent-bridge status
./bin/wa-agent-bridge send "hello from cli"
./bin/wa-agent-bridge notify --kind money_reply --summary "invoice paid"
./bin/wa-agent-bridge test-reply "yo whats up"
```

## Configuration

| Variable | Default | Service | Description |
| --- | --- | --- | --- |
| `WA_BRIDGE_DATA_DIR` | `./data` | Both | Shared runtime dir (`wa_session.db`, `chat.db`, `qr.png`, `tmp/`) |
| `WA_BRIDGE_LISTEN` | `127.0.0.1:8831` | Bridge | Bridge HTTP bind address |
| `WA_BRAIN_URL` | `http://127.0.0.1:8832` | Bridge / CLI | Brain base URL |
| `WA_BRAIN_LISTEN` | `127.0.0.1:8832` | Brain | Brain HTTP bind address |
| `WA_BRIDGE_URL` | `http://127.0.0.1:8831` | Brain / CLI | Bridge base URL (set to `http://bridge:8831` in Docker) |
| `WA_BRAIN_LLM_URL` | `http://127.0.0.1:11434/v1` | Brain | OpenAI-compatible `/v1` chat completions base URL |
| `WA_BRAIN_AGENT_CMD` | *(unset)* | Brain | Headless agent command (e.g. `my-agent --flag`) |
| `WA_BRAIN_STATE_FILE` | `./STATE.md` | Brain | Optional status markdown injected into prompts |
| `WA_BRAIN_CONTEXT_FILE` | `$WA_BRIDGE_DATA_DIR/context.md` | Brain | Optional extra context file injected into prompts |
| `WA_BRAIN_SEARCH_BIN` | *(unset)* | Brain | Optional FTS CLI returning JSON hits (`--json <query>`) |

Outbound `POST /notify` messages are gated to five allowed kinds: `decision_now`, `money_reply`, `person_reply`, `deadline_24h`, and `stale_check`. Everything else is logged to `suppressed_log` and dropped.

## Contract Verification & Tests

Run the full cross-language verification suite (including `protocol/fixtures.json` contract tests in both Go and Python):

```bash
(cd bridge && go vet ./... && go test -v ./...)
PYTHONPATH=. python3 -m pytest -v
ruff check brain
```

## License

[MIT](LICENSE)
