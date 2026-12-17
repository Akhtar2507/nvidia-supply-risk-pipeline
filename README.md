# NVIDIA Supply-Risk Early Warning

A small pipeline that watches supply-chain headlines about NVIDIA, asks an **LLM** to assess the risk, checks the answer in Python, and posts a structured alert to Slack. It is built as a worked example of a reliable **System 1 → System 2 handshake** over APIs and JSON.

## Why

NVIDIA's GPU launches have repeatedly been hit by supply problems: Samsung 8nm yield and GDDR6 shortages around the RTX 3080 launch in 2020, and memory (GDDR7/HBM) and advanced-packaging (CoWoS) constraints more recently. Procurement teams need early warning so they can act before prices rise or launches slip. This project turns news headlines into alerts with a recommended action.

## How it works

```
Headlines (stdin)
      |
      v
input_validation.py     clean the text, reject empty / too short / no letters
      |
      v
llm_transform.py        ONE LLM call per headline -> JSON
      |                 {category, severity, confidence, recommended_action}
      v
output_validation.py    check the LLM's JSON in Python (invalid -> one retry,
      |                 then fall back to keywords), then check the full event
      v                 against the contract nv.supply.signal/v1
integration.py          Slack chat.postMessage, retries, ledger, Acknowledge button
      |
      v  ok:true + ts  = acknowledgment
Ledger records the event as delivered
```

`supply_signal_pipeline.py` connects the four modules and holds the demo and the command-line options.

## The LLM step

For each headline the script makes one call to an LLM and asks for **only** a JSON object:

```json
{"category": "foundry yield or wafer supply", "severity": 0.6,
 "confidence": 0.85, "recommended_action": "..."}
```

The reply is never trusted as it comes. `validate_llm_result` in `output_validation.py` checks that:

- all four keys are present
- `category` is one of the allowed labels
- `severity` and `confidence` are numbers from 0 to 1 (not strings, not booleans)
- `recommended_action` is non-empty text of at most 200 characters

JSON inside code fences or surrounded by text is accepted. If the reply fails a check, it is sent back to the model once with the reasons. After two bad replies, or if the call fails (network error, rejected request), the script prints `llm fallback (...)` and uses the keyword classifier instead. An invalid LLM answer therefore never reaches Slack. The headline is described to the model as untrusted data, and the Python checks are the second line of defence against odd output.

Supported providers (`LLM_PROVIDER`):

| Provider | Default URL | Default model | Needs |
|---|---|---|---|
| `anthropic` | `https://api.anthropic.com/v1/messages` | `claude-haiku-5-5` | `LLM_API_KEY` (Anthropic Console key, with credit) |
| `openai` (default) | `http://localhost:11434/v1/chat/completions` | `llama3.2` | Ollama running locally (no key), or any OpenAI-style service with `LLM_URL`, `LLM_MODEL`, `LLM_API_KEY` |

## The handshake

| Concern | How it is handled |
|---|---|
| Authentication | Bearer tokens for Slack, API key for the LLM |
| Contract | One versioned JSON schema, `nv.supply.signal/v1`, checked before sending |
| Real acknowledgment | Slack returns HTTP 200 even on failure, so the script checks `ok: true` and a `ts` in the response body |
| Idempotency | A stable `event_id` plus a ledger. An event is recorded only after Slack confirms it, so reruns never post duplicates |
| Rate limits | HTTP 429 is handled by waiting for `Retry-After` |
| Retries | 5xx and network errors back off exponentially with jitter. Auth and channel errors stop immediately |
| Timeouts | Treated as "unknown", since Slack may have posted. A production version should check channel history by `event_id` before resending |
| Return path | Requests from the Acknowledge button are verified with Slack's HMAC-SHA256 signature and a 5-minute replay window |

## Requirements

- Python 3.8 or newer
- No third-party packages for the core and the LLM step (standard library only)

## Quick start (no accounts needed)

Run from the repository root:

```
python3 src/supply_signal_pipeline.py --demo
```

This starts a mock LLM, a mock Hugging Face service and a mock Slack. It injects a 429, a 503 and an `ok:false` response and checks that every alert is delivered once. It also tests the LLM step: valid JSON, JSON inside code fences, a retry after a bad reply, rejection of invalid values, the keyword fallback, and the Anthropic request format. A passing run ends with:

```
ALL HANDSHAKE CHECKS PASSED
```

The demo uses a **mock** LLM, not a real model.

## Live mode

### 1. Create a Slack bot

1. Go to <https://api.slack.com/apps> and choose **Create New App**, then **From scratch**.
2. Add the bot scope `chat:write` and install the app to your workspace.
3. Copy the **Bot User OAuth Token** (it starts with `xoxb-`).
4. Create a channel, for example `nvidia-supply-test`, and invite the bot with `/invite @YourBotName`.

### 2. Get an LLM API key (for `--classifier llm`)

1. Sign in at <https://platform.claude.com> and add a few dollars of credit under Billing. A Claude app subscription does not include API access.
2. Open **Settings → API keys**, choose **Create key**, and copy the key straight away. It starts with `sk-ant-` and is shown only once.

### 3. Set environment variables

```
export SLACK_BOT_TOKEN=xoxb-...
export SLACK_CHANNEL=C0123456789     # a channel ID is more reliable than a name
export LLM_PROVIDER=anthropic
export LLM_API_KEY=sk-ant-...
# optional: LLM_MODEL, LLM_URL
```

### 4. Run

```
rm -f ledger.json
echo "Samsung fab struggles to ship enough good dies" | python3 src/supply_signal_pipeline.py --live --classifier llm
```

Success looks like `Slack OK`, then a line starting with `ack`, and an alert in your Slack channel. **There must be no `llm fallback` line**; if there is, the alert came from the keyword classifier, not the LLM.

Choose how headlines are classified with `--classifier`:

| Option | Behaviour | Cost |
|---|---|---|
| `keywords` (default) | Keyword rules only | Free |
| `llm` | One LLM call per headline, JSON validated in Python, keywords as fallback | Pay per call (small) |
| `hybrid` | Keywords first; a local model is asked only for headlines the keywords miss | Free, needs `pip install transformers torch` and a ~1.6 GB download |
| `local` | Local zero-shot model for every headline | Free, slower |
| `hf` | Hosted Hugging Face zero-shot model (needs `HF_TOKEN` and account credits) | Pay per call |

`keywords`, `hybrid`, `local` and `hf` only pick a label and use a fixed table for severity and action. Only `llm` produces severity and the recommended action itself.

### 5. Make the Acknowledge button work

The button needs a small server that Slack can reach over https.

1. Slack app > **Basic Information** > **App Credentials**: copy the **Signing Secret**.
2. In a terminal: `export SLACK_SIGNING_SECRET=...` then `python3 src/supply_signal_pipeline.py --serve` (default port 3000, change with `--port`).
3. Expose that port over https with a tunnel tool of your choice, for example `cloudflared tunnel --url http://localhost:3000`.
4. Slack app > **Interactivity & Shortcuts**: switch it on and set **Request URL** to `https://<your-tunnel>/slack/interactive`.
5. Click **Acknowledge** on an alert. The button disappears and the message shows who acknowledged it. Clicking twice does nothing extra.

Running the same headline again prints `skip ... already delivered`. To send it again, delete `ledger.json`.

## Troubleshooting

| Message | Meaning and fix |
|---|---|
| `invalid_auth` / `Slack rejected the token` | The token is wrong, truncated, or not exported in this terminal window |
| `not_in_channel` | The bot is not in the channel. Run `/invite @YourBotName` there |
| `channel_not_found` | Wrong channel. Use the channel ID |
| `llm fallback (HTTP 401 ...)` | Wrong or missing `LLM_API_KEY`, or not exported in this terminal |
| `llm fallback (HTTP 400 ... credit balance is too low)` | Add credit in the Console under Billing |
| `llm fallback (HTTP 400 ... temperature is deprecated ...)` | An older `llm_transform.py` is installed. Use the current version |
| `llm fallback (HTTP 404 ...)` | Model name not accepted. Set `LLM_MODEL` to a model your key can use |
| `llm fallback (<urlopen error ...>)` with the default provider | Nothing is listening on localhost:11434. Start Ollama, or set `LLM_PROVIDER=anthropic` |
| `llm reply rejected ...` | The model's JSON failed a check. The script retries once, then falls back to keywords |
| `skip ... (already delivered)` | The headline is in `ledger.json`. Delete it to send again (the LLM is still called first) |
| `hf fallback (HTTP 402)` | Hugging Face wants credits. Use `--classifier llm` or `keywords` |
| `ModuleNotFoundError: input_validation` (or another module) | The files in `src/` are incomplete. All five `.py` files must be in the same folder |
| `Set these environment variables first` | A required variable is missing |
| Acknowledge shows a warning triangle | The `--serve` server or tunnel is not running, or the Request URL or signing secret is wrong |

## Cost and time to deliver

| Option | Cost | Time to value |
|---|---|---|
| Keyword rules to Slack | Near zero | Days |
| One LLM call per headline with Python validation (current) | Small cost per headline | Days to a week |
| Run a model locally | Free, needs a large download | About a week |
| Fine-tuned model with dashboards | Medium to high | 6 to 10 weeks |
| Commercial risk platform | Highest | 1 to 3 months |

## Limitations

- The LLM step was run live against the Anthropic API with `claude-haiku-5-5` and a real Slack workspace. The `openai` provider (Ollama and others) is covered only by the demo's mock tests.
- The Acknowledge endpoint and the local model are covered by mock tests, but have not been run against real Slack clicks or a real model download.
- The model's severity and action text are its judgement. They are range-checked but not fact-checked, so a person should review alerts before acting on them.
- Headlines are supplied by you on stdin. There is no automatic news feed yet.
- The server binds to localhost only, so it needs a tunnel or reverse proxy to receive Slack's requests.

## Security

- Never commit tokens, API keys, `.env` files or `ledger.json`. Add `__pycache__/` to `.gitignore`.
- Tokens appear in screenshots and logs easily. If one is exposed, revoke it and create a new one.
- Headlines are untrusted input sent to a third-party API. Do not put confidential text in them.

## Files

- `src/supply_signal_pipeline.py`: connects the modules; demo and command-line options
- `src/input_validation.py`: cleans and checks incoming headlines
- `src/llm_transform.py`: the LLM call, JSON parsing, classifiers and event builder
- `src/output_validation.py`: checks the LLM's JSON and the final event
- `src/integration.py`: Slack delivery, ledger, signature check, Acknowledge endpoint
- `AGENTS.md`, `CONTRACTS.md`: guidance for AI assistants and the data contract
- `ledger.json`, `ack_ledger.json`: created at runtime (not committed)
