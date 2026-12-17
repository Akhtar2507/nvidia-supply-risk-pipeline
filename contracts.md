# contracts.md

The interface agreements between **System 1** (the LLM step, with keyword rules as fallback) and **System 2** (Slack). This file is the reference for anyone changing either side. It describes what the code in `src/` does today.

## 1. Overview

```
headline -> input_validation -> System 1: LLM call -> JSON -> validate_llm_result
                                       (invalid: retry once, then keyword fallback)
         -> build event (nv.supply.signal/v1) -> validate_event
         -> System 2 (Slack) chat.postMessage  --------->  Slack
                                      <---------  {"ok":true,"ts":"..."}   <- acknowledgment
         -> record event_id in ledger
                                      <---------  button click (--serve)
         -> verify signature, update message
```

Three contracts exist:

1. System 1: the LLM request and its JSON reply, plus the older classifiers (Section 2)
2. The canonical event, `nv.supply.signal/v1` (Section 3)
3. The Slack delivery and acknowledgment (Sections 4 and 5)

## 2. Contract: System 1

### The LLM step (`--classifier llm`)

One call per headline. The system prompt tells the model that the headline is untrusted data and to answer with only a JSON object. The user message is `Headline: <text>`.

| Provider (`LLM_PROVIDER`) | Request | Reply text is read from |
|---|---|---|
| `anthropic` | `POST https://api.anthropic.com/v1/messages` with `x-api-key`, `anthropic-version: 2023-06-01`, body `model`, `max_tokens`, `system`, `messages`. No `temperature` | `content[].text` |
| `openai` (default) | `POST <LLM_URL>` (default Ollama at `http://localhost:11434/v1/chat/completions`) with optional `Authorization: Bearer`, body `model`, `temperature`, `response_format: json_object`, `messages` | `choices[0].message.content` |

Required reply (the model's JSON):

```json
{
  "category": "foundry yield or wafer supply",
  "severity": 0.6,
  "confidence": 0.85,
  "recommended_action": "One short sentence telling a buyer what to do."
}
```

`validate_llm_result` (in `output_validation.py`) returns a list of problems; an empty list means the JSON is accepted:

| Field | Rule |
|---|---|
| `category` | One of the labels in the table below |
| `severity` | Number from 0 to 1 (strings and booleans are rejected) |
| `confidence` | Number from 0 to 1 (strings and booleans are rejected) |
| `recommended_action` | Non-empty text, at most 200 characters |
| all four keys | Must be present. Extra keys are ignored |

JSON inside code fences or surrounded by text is accepted (the first `{...}` is parsed).

| Situation | Pipeline behaviour |
|---|---|
| Reply is not JSON or fails `validate_llm_result` | Send it back once with the reasons. After 2 bad replies, fall back to the keyword classifier |
| HTTP 400, 401, 404, timeout, network error | No retry. Print `llm fallback (<status and provider message>)` and use the keyword classifier |
| Valid reply | `severity` and `recommended_action` come from the model and go into the event. `confidence` is rounded to 3 decimals |

### Hugging Face zero-shot (optional)

Request: `POST` to `HF_URL` (default `https://router.huggingface.co/hf-inference/models/facebook/bart-large-mnli`)

Headers: `Authorization: Bearer <HF_TOKEN>`, `Content-Type: application/json`

```json
{
  "inputs": "TSMC raises CoWoS packaging prices",
  "parameters": { "candidate_labels": ["memory shortage or memory price increase", "advanced packaging capacity", "..."] }
}
```

Accepted response shapes (the code handles both):

```json
[ { "label": "advanced packaging capacity", "score": 0.91 } ]
```
```json
{ "labels": ["advanced packaging capacity", "..."], "scores": [0.91, 0.03] }
```

The top-scoring label and its score are used.

| HTTP status | Meaning | Pipeline behaviour |
|---|---|---|
| 401 | Invalid token | Falls back to keyword classifier |
| 402 | Account needs credits | Falls back to keyword classifier |
| any other error or timeout | Service problem | Falls back to keyword classifier |

### Local model (optional)

`--classifier local` or `hybrid` uses a zero-shot model on the user's machine (`transformers`, default `facebook/bart-large-mnli`, override with `LOCAL_MODEL`). In `hybrid`, it is asked only when the keyword classifier finds nothing, and its answer is used only if the label is a supply category with confidence of 0.6 or more. If the packages are missing, it is disabled with one message and keywords are used.

### Keyword fallback

Counts keyword hits per category. Confidence is `min(0.5 + 0.15 * hits, 0.95)`. If nothing matches, the category is `not supply related` with confidence 0.9.

### Categories and weights

| Category (label) | Severity weight |
|---|---|
| memory shortage or memory price increase | 0.9 |
| advanced packaging capacity | 0.8 |
| foundry yield or wafer supply | 0.8 |
| tariff or export control | 0.7 |
| demand surge or scalping | 0.5 |
| not supply related | 0.0 (dropped, never sent) |

## 3. Contract: canonical event `nv.supply.signal/v1`

```json
{
  "schema": "nv.supply.signal/v1",
  "event_id": "5086159b33e5c92e",
  "ts": "2026-12-15T12:36:00Z",
  "source": "stdin",
  "headline": "TSMC raises CoWoS packaging prices",
  "category": "advanced packaging capacity",
  "confidence": 0.8,
  "severity": 0.64,
  "level": "medium",
  "recommended_action": "Reserve packaging slots early; evaluate alternate OSAT for non-flagship parts"
}
```

| Field | Type | Rule |
|---|---|---|
| `schema` | string | Always `nv.supply.signal/v1` |
| `event_id` | string | First 16 hex characters of SHA-256 of `"<source>\|<headline>"`. Stable, so the same input always gives the same ID |
| `ts` | string | UTC time, ISO 8601, format `YYYY-MM-DDTHH:MM:SSZ` |
| `source` | string | Where the headline came from (`stdin` in live mode) |
| `headline` | string | The text that was classified |
| `category` | string | One of the labels in Section 2 |
| `confidence` | number | 0 to 1, rounded to 3 decimals |
| `severity` | number | From the LLM (rounded to 2 decimals) with `--classifier llm`, otherwise `weight * confidence` rounded to 2 decimals |
| `level` | string | `high` if severity is 0.65 or more, `medium` if 0.4 or more, otherwise `low` |
| `recommended_action` | string | Written by the LLM when `--classifier llm` is used, otherwise taken from the category's playbook entry |

**Event check:** before delivery `validate_event` must return no problems: all fields present, `schema` equals `nv.supply.signal/v1`, `event_id` is 16 lowercase hex characters, `ts` has the format above, `source`, `headline` and `recommended_action` are non-empty, `category` is a known label, `confidence` and `severity` are between 0 and 1, and `level` matches `severity`. An event that fails is printed as `reject ... breaks the contract`, counted as `invalid`, and never delivered.

**Drop rule:** an event with category `not supply related` and level `low` is dropped and never delivered.

**Versioning policy:** adding an optional field keeps `v1`. Renaming or removing a field, or changing what a field means, requires `v2`, and both sides must be updated together.

## 4. Contract: delivery to Slack

Request: `POST https://slack.com/api/chat.postMessage`

Headers: `Authorization: Bearer <SLACK_BOT_TOKEN>`, `Content-Type: application/json; charset=utf-8`

Required bot scope: `chat:write`. The bot must be a member of the channel.

Body (abbreviated):

```json
{
  "channel": "C0123456789",
  "text": "[MEDIUM] advanced packaging capacity: TSMC raises CoWoS packaging prices",
  "metadata": {
    "event_type": "nv_supply_signal",
    "event_payload": { "event_id": "5086159b33e5c92e", "severity": "0.64" }
  },
  "blocks": [ "...section, context, action text, and an actions block..." ]
}
```

- `text` is the plain-text fallback used in notifications.
- `metadata` is the machine-readable copy of the event. `event_id` here is what allows reconciliation after an uncertain timeout.
- The actions block contains one button with `action_id` `ack_signal` and `value` equal to the `event_id`.

### Acknowledgment

Slack returns HTTP 200 even when a call fails, so the HTTP status is **not** the acknowledgment.

| Slack response | Meaning |
|---|---|
| `{"ok": true, "channel": "...", "ts": "..."}` | Delivered. Record the `event_id` in the ledger |
| `{"ok": false, "error": "..."}` | Failed. See the error table below |

### Error handling

| Condition | Action |
|---|---|
| HTTP 429 | Wait for the `Retry-After` header, then retry |
| HTTP 5xx | Exponential backoff with jitter, then retry |
| Network error or timeout | Backoff and retry. The outcome is **unknown**, because Slack may have posted the message. A production version should check channel history for the `event_id` before resending |
| `ok: false` with a transient error (for example `internal_error`, `ratelimited`) | Backoff and retry |
| `ok: false` with `invalid_auth`, `not_authed`, `token_revoked`, `channel_not_found`, `not_in_channel`, `is_archived`, `missing_scope`, `invalid_blocks` | Fatal. Stop immediately, do not retry |
| Other HTTP 4xx | Fatal |
| Out of retries (5 attempts) | Result `failed`; the event is not recorded as delivered |

## 5. Contract: idempotency ledger

- Before sending, check whether `event_id` is in the ledger. If it is, skip (result `duplicate`).
- Add the `event_id` to the ledger **only after** the `ok: true` acknowledgment.
- Live mode stores the ledger in `ledger.json` in the working directory. Demo mode uses a file in the system temp folder.
- A failed or uncertain send is never recorded, so a rerun retries it.

## 6. Contract: inbound Slack requests (Acknowledge button)

`python3 src/supply_signal_pipeline.py --serve` receives button clicks at `POST /slack/interactive` (localhost, default port 3000; Slack needs an https tunnel to reach it). It must and does:

1. Read the headers `X-Slack-Request-Timestamp` and `X-Slack-Signature` and the raw request body.
2. Reject the request if the timestamp is more than 300 seconds from the current time (replay protection).
3. Compute `"v0=" + HMAC-SHA256(signing_secret, "v0:<timestamp>:<raw body>")` and compare it with the signature using a constant-time comparison.
4. Respond with HTTP 200 quickly. Slack expects a reply within about 3 seconds.
5. Parse the form field `payload` (JSON). Only `action_id` `ack_signal` is accepted; anything else gets HTTP 400.
6. Use the button's `value` (the `event_id`) to identify the alert. If it is already in `ack_ledger.json`, do nothing.
7. After replying 200, post to the payload's `response_url` with `replace_original: true`, the original blocks without the button, and a line saying who acknowledged. Retry up to 3 times.
8. Record the `event_id` in `ack_ledger.json` only after Slack accepted that update.

Status codes returned: 200 handled, 400 malformed payload, 401 bad or missing signature or replayed timestamp, 404 wrong path.

## 7. Configuration contract

| Variable | Required | Purpose |
|---|---|---|
| `SLACK_BOT_TOKEN` | live mode | Bot User OAuth Token (starts with `xoxb-`) |
| `SLACK_CHANNEL` | live mode | Channel ID (preferred) or name |
| `LLM_PROVIDER` | `--classifier llm` | `anthropic` or `openai` (default `openai`) |
| `LLM_API_KEY` | `--classifier llm` with `anthropic` | API key from the Claude Console (starts with `sk-ant-`). Optional for a local Ollama |
| `LLM_URL`, `LLM_MODEL` | optional | Override the endpoint and model. Defaults: Anthropic `claude-haiku-5-5`; OpenAI-style `llama3.2` on localhost:11434 |
| `HF_TOKEN` | `--classifier hf` only | Hugging Face token. Without working credits, the keyword fallback is used |
| `HF_URL` | optional | Overrides the model endpoint |
| `SLACK_SIGNING_SECRET` | `--serve` | Signing Secret from the Slack app's Basic Information page |
| `LOCAL_MODEL` | optional | Overrides the local model name |

## 8. Verifying the contracts

Run `python3 src/supply_signal_pipeline.py --demo`. It runs the pipeline against a mock LLM and a mock Slack, injects a 429, a 503 and an `ok:false` response and expects: 5 messages delivered once each, 0 duplicates on a second pass, the signature check accepting valid requests and rejecting tampered or replayed ones, the LLM step accepting valid JSON and rejecting or retrying bad JSON, an LLM-built event passing `validate_event`, the hybrid classifier asking the (stub) model only on keyword misses, and the Acknowledge endpoint updating a message once, ignoring double clicks and rejecting bad signatures. A pass ends with `ALL HANDSHAKE CHECKS PASSED`.
