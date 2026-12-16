# AGENTS.md

Guidance for AI coding agents working in this repository.

## What this project is

An early-warning pipeline for NVIDIA supply-chain risk.

- **System 1:** classifies supply-chain headlines (Hugging Face zero-shot model, with a keyword classifier as fallback).
- **System 2:** Slack. Each relevant headline becomes a JSON alert posted with `chat.postMessage`.
- The point of the project is a reliable **handshake** between the two systems, so changes must not weaken it (see "Handshake rules").

## Layout

- `supply_signal_pipeline.py`: the whole pipeline. Python standard library only, no third-party dependencies.
- `ledger.json`: created at runtime in `--live` mode. It records delivered event IDs. Do not commit it.

## Commands

```
python3 supply_signal_pipeline.py --demo     # local mock Hugging Face + mock Slack, no accounts needed
python3 supply_signal_pipeline.py --live     # real services; reads headlines from stdin, one per line
echo "TSMC raises CoWoS packaging prices" | python3 supply_signal_pipeline.py --live
```

`--live` requires these environment variables: `HF_TOKEN`, `SLACK_BOT_TOKEN`, `SLACK_CHANNEL` (a channel ID such as `C0123456789` is more reliable than a name). Optional: `HF_URL` overrides the model endpoint.

## How to verify a change

Run `python3 -I supply_signal_pipeline.py --demo`. It injects a 429, a 503 and an `ok:false` response, then checks that:

- all 5 relevant headlines are delivered after retries and 1 irrelevant one is dropped,
- a second pass over the same input sends 0 duplicates,
- the inbound Slack signature check accepts a valid request and rejects a tampered or replayed one.

A passing run ends with `ALL HANDSHAKE CHECKS PASSED`. Do not report a change as working unless this passes. `--live` cannot be tested without real tokens, so say so when you did not run it.

## Handshake rules (do not break these)

1. **Acknowledge on the body, not the status code.** Slack returns HTTP 200 even on failure. A delivery counts only when the response has `ok: true` and a `ts`.
2. **Commit to the ledger only after that acknowledgment.** Never record an event as delivered before Slack confirms it.
3. **Keep `event_id` stable.** It is a hash of the source and headline, and it is what makes retries and reruns idempotent.
4. **Retry policy:** HTTP 429 waits for `Retry-After`. 5xx, network errors and `ok:false` with a transient error use exponential backoff with jitter. Errors in the `FATAL` set (auth, channel, scope problems) stop immediately and are never retried.
5. **A timeout is "unknown", not "failed".** Slack may have posted the message. A production version should reconcile with `conversations.history` using the `event_id` in the message metadata before resending.
6. **Verify inbound Slack requests.** Use the HMAC-SHA256 signature with a 5-minute replay window. Any new endpoint (for example the Acknowledge button) must use `verify_slack_signature`.
7. **The JSON contract is versioned:** `nv.supply.signal/v1`. If you change fields, bump the version and update both sides.

## Conventions

- Keep it standard library only unless the user asks for a dependency.
- Never hardcode or print tokens. Read them from environment variables, and keep them out of logs, commits and screenshots.
- Keep the offline keyword classifier working. It is the fallback when Hugging Face fails, and the default while hosted inference is unavailable.
- Error messages should say what the user should do next (for example which variable is missing).

## Known limitations

- **Hugging Face:** the hosted zero-shot endpoint now returns HTTP 402 unless the account has credits. The script falls back to keywords. A local `--local` model option has been discussed but not built.
- **Acknowledge button:** the Slack message includes it, but no endpoint handles the click yet. Slack will show a warning if it is pressed.
- **Not run against live services by the author:** the Hugging Face and Slack paths were only exercised through the user's own manual test. Treat the real-service behaviour as lightly tested.

## Do not

- Do not remove or reorder the ack-then-commit logic in `deliver`.
- Do not treat an HTTP 200 from Slack as success without checking `ok`.
- Do not commit `ledger.json`, tokens or `.env` files.
