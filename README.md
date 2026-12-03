# wa-agent-bridge

Self-hosted bridge between WhatsApp's "Message Yourself" chat and a local agent/reply server. A small Go daemon (`whatsmeow`) holds the WhatsApp multi-device session and drops every chat except your own self-chat; a stdlib-only Python HTTP server handles routing, OpenAI-compatible chat replies, optional voice-note transcription, gated outbound notifications, and single-lane subprocess tasks.

## How it is split

- `bridge/` (Go): owns the WhatsApp session (`wa_session.db`), QR pairing (`GET /qr`), inbound filtering, outbound echo suppression, and `POST /send` on `:8831`.
- `brain/` (Python 3.11+, stdlib only): owns conversation memory (`chat.db` in SQLite WAL mode), reply routing (`POST /inbound`), allow-listed notifications (`POST /notify`), and the subprocess job runner on `:8832`.
- `protocol/`: JSON Schema (`schema.json`) and shared wire fixtures (`fixtures.json`) tested by both `bridge/contract_test.go` and `brain/tests/test_contract.py`.

## Quickstart

### Docker Compose

```bash
export WA_BRAIN_LLM_URL=http://host.docker.internal:11434/v1
export WA_BRAIN_LLM_MODEL=llama3.2

docker compose up --build -d
./bin/wa-agent-bridge qr
./bin/wa-agent-bridge status
```

### Local (Go + Python 3.11+)

Start the Go bridge in terminal 1:

```bash
cd bridge
go build -o wa-agent-bridge .
WA_BRIDGE_DATA_DIR=../data ./wa-agent-bridge
```

Start the Python brain in terminal 2:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e .

WA_BRIDGE_DATA_DIR=./data \
WA_BRAIN_LLM_URL=http://127.0.0.1:11434/v1 \
wa-agent-bridge serve
```

Pair WhatsApp and test the loop in terminal 3:

```bash
wa-agent-bridge qr
wa-agent-bridge status
wa-agent-bridge send "hello from cli"
wa-agent-bridge notify --kind money_reply --summary "invoice paid"
wa-agent-bridge test-reply "status check"
```

## Configuration

| Variable | Default | Service | Notes |
| --- | --- | --- | --- |
| `WA_BRIDGE_DATA_DIR` | `./data` | Both | Runtime state (`wa_session.db`, `chat.db`, `qr.png`, `tmp/`) |
| `WA_BRIDGE_LISTEN` | `127.0.0.1:8831` | Bridge | Bridge HTTP bind address |
| `WA_BRAIN_URL` | `http://127.0.0.1:8832` | Bridge / CLI | Brain base URL |
| `WA_BRAIN_LISTEN` | `127.0.0.1:8832` | Brain | Brain HTTP bind address |
| `WA_BRIDGE_URL` | `http://127.0.0.1:8831` | Brain / CLI | Bridge base URL (`http://bridge:8831` in Docker) |
| `WA_BRAIN_LLM_URL` | `http://127.0.0.1:11434/v1` | Brain | OpenAI-compatible `/v1` base URL |
| `WA_BRAIN_LLM_API_KEY` | *(unset)* | Brain | Optional Bearer token sent to the LLM endpoint |
| `WA_BRAIN_LLM_MODEL` | `local-model` | Brain | Default model name sent to `/chat/completions` (set to your server's model ID) |
| `WA_BRAIN_LLM_FAST_MODEL` | *(same as `LLM_MODEL`)* | Brain | Optional smaller/faster model for short casual replies |
| `WA_BRAIN_LLM_VERIFY_MODEL` | *(same as `LLM_MODEL`)* | Brain | Optional model used for advisor/verification replies |
| `WA_BRAIN_SYSTEM_PROMPT` | *(built-in short chat prompt)* | Brain | Inline system prompt override |
| `WA_BRAIN_SYSTEM_PROMPT_FILE` | *(unset)* | Brain | File path for system prompt override |
| `WA_BRAIN_AGENT_CMD` | *(unset)* | Brain | Optional command invoked for agent tasks |
| `WA_BRAIN_AGENT_CWD` | *(current working dir)* | Brain | Working directory for agent subprocesses |
| `WA_BRAIN_STATE_FILE` | `./STATE.md` | Brain | Optional status markdown appended to prompt context |
| `WA_BRAIN_CONTEXT_FILE` | `$WA_BRIDGE_DATA_DIR/context.md` | Brain | Optional extra context file |
| `WA_BRAIN_SEARCH_BIN` | *(unset)* | Brain | Optional search CLI returning JSON hits (`--json <query>`) |

Outbound `POST /notify` requests are restricted to five allowed kinds: `decision_now`, `money_reply`, `person_reply`, `deadline_24h`, and `stale_check`. Anything else is recorded in `suppressed_log` and dropped instead of waking your phone.

## Implementation notes

Three WhatsApp and subprocess edge cases drove the core design:

1. **LID self-chat addressing (`bridge/filter.go`, `bridge/main.go`):** linked WhatsApp devices may deliver self-chat messages addressed to your Linked Identity (`@lid`) rather than your phone JID (`@s.whatsapp.net`), and `OwnLID` is sometimes populated only after the `Connected` event. The bridge normalizes and tracks both `OwnJID` and `OwnLID`, accepting only those two chats while dropping groups, broadcasts, and all other JIDs/LIDs.
2. **Pre-send echo suppression (`bridge/sender.go`, `bridge/sentids.go`):** outbound replies echo back over the WhatsApp WebSocket as inbound self-chat events, often before `SendMessage` returns. The bridge generates the message ID up front (`GenerateMessageID`) and persists it in SQLite (`sent_ids`, 24-hour TTL) before transmitting so echoes cannot loop even across restarts.
3. **Process-group cancellation (`brain/agent.py`):** agent tasks spawn in their own session (`start_new_session=True`). Texting `stop` records the cancelled job ID under lock and sends `SIGTERM` (escalating to `SIGKILL` after 2s) to the entire process group via `os.killpg` so child pipelines do not stay orphaned.

## Limitations

- Uses `whatsmeow`, which speaks WhatsApp's unofficial multi-device Web protocol; upstream protocol changes can break pairing or delivery until `whatsmeow` is updated.
- Strictly single-user self-chat by design. Group chats and DMs from other contacts are intentionally dropped in Go and never forwarded to the brain.
- Runs one agent subprocess at a time in a single-node SQLite setup; it is not built for multi-tenant or high-concurrency workloads.
- Voice-note transcription requires an external transcription endpoint or local Whisper binary if enabled.

## Tests

```bash
(cd bridge && go vet ./... && go test -race -v ./...)
ruff check brain && ruff format --check brain
pytest -v
```

## License

[MIT](LICENSE)
