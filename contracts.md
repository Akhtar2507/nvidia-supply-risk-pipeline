# CONTRACTS.md

The interface agreements between **System 1** (classifier, Hugging Face or keyword rules) and **System 2** (Slack). This file is the reference for anyone changing either side. It describes what `supply_signal_pipeline.py` does today.

## 1. Overview

```
System 1 (classify)            Pipeline                      System 2 (Slack)
-------------------            --------                      ----------------
headline  ---------------->  build event JSON  --------->  chat.postMessage
                              (nv.supply.signal/v1)
                                                  <-------  {"ok":true,"ts":"..."}   <- acknowledgment
                              record event_id in ledger
                                                  <-------  button click (not built yet)
                              verify signature
```

Three contracts exist:

1. System 1 request and response (Section 2)
2. The canonical event, `nv.supply.signal/v1` (Section 3)
3. The Slack delivery and acknowledgment (Sections 4 and 5)

## 2. Contract: System 1 classifier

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
| `severity` | number | `weight * confidence`, rounded to 2 decimals |
| `level` | string | `high` if severity is 0.65 or more, `medium` if 0.4 or more, otherwise `low` |
| `recommended_action` | string | Taken from the category's playbook entry |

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

The endpoint that receives button clicks is **not implemented yet**. When it is built, it must:

1. Read the headers `X-Slack-Request-Timestamp` and `X-Slack-Signature` and the raw request body.
2. Reject the request if the timestamp is more than 300 seconds from the current time (replay protection).
3. Compute `"v0=" + HMAC-SHA256(signing_secret, "v0:<timestamp>:<raw body>")` and compare it with the signature using a constant-time comparison.
4. Respond with HTTP 200 quickly. Slack expects a reply within about 3 seconds.
5. Use the button's `value` (the `event_id`) to identify which alert was acknowledged.

The function `verify_slack_signature` already implements steps 2 and 3.

## 7. Configuration contract

| Variable | Required | Purpose |
|---|---|---|
| `SLACK_BOT_TOKEN` | live mode | Bot User OAuth Token (starts with `xoxb-`) |
| `SLACK_CHANNEL` | live mode | Channel ID (preferred) or name |
| `HF_TOKEN` | live mode | Hugging Face token. Without working credits, the keyword fallback is used |
| `HF_URL` | optional | Overrides the model endpoint |

## 8. Verifying the contracts

Run `python3 supply_signal_pipeline.py --demo`. It injects a 429, a 503 and an `ok:false` response and expects: 5 messages delivered once each, 0 duplicates on a second pass, and the signature check accepting valid requests and rejecting tampered or replayed ones. A pass ends with `ALL HANDSHAKE CHECKS PASSED`.
