# NVIDIA Supply-Risk Early Warning

A small pipeline that watches supply-chain headlines about NVIDIA, classifies the risk, and posts a structured alert to Slack. It is built as a worked example of a reliable **System 1 → System 2 handshake** over APIs and JSON.

## Why

NVIDIA's GPU launches have repeatedly been hit by supply problems: Samsung 8nm yield and GDDR6 shortages around the RTX 3080 launch in 2020, and memory (GDDR7/HBM) and advanced-packaging (CoWoS) constraints more recently. Procurement teams need early warning so they can act before prices rise or launches slip. This project turns news headlines into alerts with a recommended action.

## How it works

```
Headlines (stdin)
      |
      v
System 1: classifier ---> JSON event (nv.supply.signal/v1)
  - Hugging Face zero-shot model (optional)
  - keyword classifier (default fallback)
      |
      v  chat.postMessage (Bearer token)
System 2: Slack channel
      |
      v  ok:true + ts  = acknowledgment
Ledger records the event as delivered
```

Each alert contains the category (memory, packaging, foundry yield, tariff/export control, demand/scalping), a severity score, a confidence value, a recommended action, and an Acknowledge button.

## The handshake

| Concern | How it is handled |
|---|---|
| Authentication | Bearer tokens for both systems |
| Contract | One versioned JSON schema, `nv.supply.signal/v1` |
| Real acknowledgment | Slack returns HTTP 200 even on failure, so the script checks `ok: true` and a `ts` in the response body |
| Idempotency | A stable `event_id` plus a ledger. An event is recorded only after Slack confirms it, so reruns never post duplicates |
| Rate limits | HTTP 429 is handled by waiting for `Retry-After` |
| Retries | 5xx and network errors back off exponentially with jitter. Auth and channel errors stop immediately |
| Timeouts | Treated as "unknown", since Slack may have posted. A production version should check channel history by `event_id` before resending |
| Return path | Requests from the Acknowledge button are verified with Slack's HMAC-SHA256 signature and a 5-minute replay window |

## Requirements

- Python 3.8 or newer
- No third-party packages (standard library only)

## Quick start (no accounts needed)

```
python3 supply_signal_pipeline.py --demo
```

This starts mock Hugging Face and Slack servers, injects a 429, a 503 and an `ok:false` response, and checks that every alert is delivered once. A passing run ends with:

```
ALL HANDSHAKE CHECKS PASSED
```

## Live mode

### 1. Create a Slack bot

1. Go to <https://api.slack.com/apps> and choose **Create New App**, then **From scratch**.
2. Add the bot scope `chat:write` and install the app to your workspace.
3. Copy the **Bot User OAuth Token** (it starts with `xoxb-`).
4. Create a channel, for example `nvidia-supply-test`, and invite the bot with `/invite @YourBotName`.

### 2. Optional: Hugging Face

The hosted zero-shot endpoint currently requires account credits (it returns HTTP 402 otherwise). Without credits the script falls back to its keyword classifier automatically. To use Hugging Face, create a token at <https://huggingface.co/settings/tokens> with access to Inference Providers.

### 3. Set environment variables

```
export HF_TOKEN=hf_...
export SLACK_BOT_TOKEN=xoxb-...
export SLACK_CHANNEL=C0123456789     # a channel ID is more reliable than a name
# optional: export HF_URL=<model endpoint>
```

### 4. Run

```
echo "TSMC raises CoWoS packaging prices" | python3 supply_signal_pipeline.py --live
```

Success looks like a line starting with `ack` in the terminal and an alert in your Slack channel. Running the same headline again prints `skip ... already delivered`. To send it again, delete `ledger.json`.

## Troubleshooting

| Message | Meaning and fix |
|---|---|
| `invalid_auth` / `Slack rejected the token` | The token is wrong, truncated, or not exported in this terminal window. Copy it again with the Copy button |
| `not_in_channel` | The bot is not in the channel. Run `/invite @YourBotName` there |
| `channel_not_found` | Wrong channel. Use the channel ID |
| `hf fallback (HTTP 401)` | Bad Hugging Face token |
| `hf fallback (HTTP 402)` | Hugging Face wants credits. Add credits, or keep using the keyword classifier |
| `SyntaxError` on line 1 or 3 | The file was damaged by copy and paste. Download it instead of copying the text |
| `KeyError: 'HF_TOKEN'` | An environment variable is missing |

## Cost and time to deliver

| Option | Cost | Time to value |
|---|---|---|
| Keyword rules to Slack (current default) | Near zero | Days |
| Add a hosted Hugging Face model | Pay per call (credits) | About a week |
| Run the model locally | Free, needs a ~1.6 GB download | About a week |
| Fine-tuned model with dashboards | Medium to high | 6 to 10 weeks |
| Commercial risk platform | Highest | 1 to 3 months |

## Limitations

- The Acknowledge button is shown but no endpoint handles the click yet.
- Real Hugging Face and Slack behaviour has only been lightly tested.
- Headlines are supplied by you on stdin. There is no automatic news feed yet.

## Security

- Never commit tokens, `.env` files or `ledger.json`.
- Tokens appear in screenshots and logs easily. If one is exposed, revoke it and create a new one.

## Files

- `supply_signal_pipeline.py`: the pipeline
- `AGENTS.md`: guidance for AI coding assistants working in this repo
- `ledger.json`: created at runtime (not committed)
