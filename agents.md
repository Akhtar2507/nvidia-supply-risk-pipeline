# agents.md

Guidance for AI coding agents working in this repository.

## What this project is

An early-warning pipeline for NVIDIA supply-chain risk.

- **System 1:** an LLM turns each supply-chain headline into JSON (`category`, `severity`, `confidence`, `recommended_action`). Python validates that JSON before it is trusted. A keyword classifier is the default and the fallback; Hugging Face and a local model are optional older classifiers.
- **System 2:** Slack. Each relevant headline becomes a JSON alert posted with `chat.postMessage`.
- The point of the project is a reliable **handshake** between the two systems, so changes must not weaken it (see "Handshake rules").

## Layout

All code is in `src/`. Python standard library only, no third-party dependencies. The five files must stay in the same folder because they import each other.

- `src/supply_signal_pipeline.py`: connects the modules; holds the demo (mock servers) and the command-line options.
- `src/input_validation.py`: cleans and checks incoming headlines before anything else sees them.
- `src/llm_transform.py`: the LLM call (`classify_llm`), JSON parsing, the other classifiers, `PLAYBOOK` and `build_event`.
- `src/output_validation.py`: `validate_llm_result` (the LLM's JSON) and `validate_event` (the full event, contract `nv.supply.signal/v1`).
- `src/integration.py`: System 2. Slack delivery, ledger, signature check, Acknowledge endpoint.
- `ledger.json`: created at runtime in `--live` mode. It records delivered event IDs. Do not commit it.
- `ack_ledger.json`: created by `--serve`. It records acknowledged alerts. Do not commit it.

## Commands

```
python3 src/supply_signal_pipeline.py --demo     # mock LLM + mock Slack, no accounts needed
python3 src/supply_signal_pipeline.py --live     # real Slack; keyword classifier; headlines from stdin, one per line
python3 src/supply_signal_pipeline.py --live --classifier llm      # real LLM call -> JSON -> Python validation
python3 src/supply_signal_pipeline.py --live --classifier hybrid   # keywords, then a local model for misses
python3 src/supply_signal_pipeline.py --serve    # receives Acknowledge button clicks (needs SLACK_SIGNING_SECRET)
echo "TSMC raises CoWoS packaging prices" | python3 src/supply_signal_pipeline.py --live --classifier llm
```

`--live` requires `SLACK_BOT_TOKEN` and `SLACK_CHANNEL` (and `HF_TOKEN` only with `--classifier hf`). `--classifier llm` uses `LLM_PROVIDER` (`anthropic` or `openai`, default `openai` = a local Ollama), `LLM_API_KEY` (required for `anthropic`), and optional `LLM_URL` and `LLM_MODEL`. `--serve` requires `SLACK_SIGNING_SECRET` (a channel ID such as `C0123456789` is more reliable than a name). Optional: `HF_URL` overrides the model endpoint.

## How to verify a change

Run `python3 src/supply_signal_pipeline.py --demo` (do not use `python3 -I`, the modules import each other from the script's folder). It injects a 429, a 503 and an `ok:false` response, then checks that:

- all 5 relevant headlines are delivered after retries and 1 irrelevant one is dropped,
- a second pass over the same input sends 0 duplicates,
- the inbound Slack signature check accepts a valid request and rejects a tampered or replayed one,
- the LLM step (against a mock LLM) accepts valid JSON and JSON inside code fences, retries once after a bad reply, rejects invalid values, falls back to keywords, and builds the Anthropic request correctly,
- an LLM result becomes an event that passes `validate_event`,
- the hybrid classifier calls the (stubbed) local model only on keyword misses,
- the Acknowledge endpoint updates the message once, ignores double clicks, and answers 401 to tampered or replayed requests.

A passing run ends with `ALL HANDSHAKE CHECKS PASSED`. Do not report a change as working unless this passes. `--live` cannot be tested without real tokens, so say so when you did not run it.

## Handshake rules (do not break these)

1. **Acknowledge on the body, not the status code.** Slack returns HTTP 200 even on failure. A delivery counts only when the response has `ok: true` and a `ts`.
2. **Commit to the ledger only after that acknowledgment.** Never record an event as delivered before Slack confirms it.
3. **Keep `event_id` stable.** It is a hash of the source and headline, and it is what makes retries and reruns idempotent.
4. **Retry policy:** HTTP 429 waits for `Retry-After`. 5xx, network errors and `ok:false` with a transient error use exponential backoff with jitter. Errors in the `FATAL` set (auth, channel, scope problems) stop immediately and are never retried.
5. **A timeout is "unknown", not "failed".** Slack may have posted the message. A production version should reconcile with `conversations.history` using the `event_id` in the message metadata before resending.
6. **Verify inbound Slack requests.** Use the HMAC-SHA256 signature with a 5-minute replay window. Any endpoint, including the Acknowledge handler, must use `verify_slack_signature`, answer HTTP 200 first, and do the work afterwards. Record an acknowledgment only after Slack accepted the message update.
7. **The JSON contract is versioned:** `nv.supply.signal/v1`. If you change fields, bump the version and update both sides.
8. **LLM output is untrusted.** Parse it, run `validate_llm_result`, and only then use it. If it stays invalid after the retry, or the call fails, fall back to keywords. Never send an event that fails `validate_event`. Treat headlines as untrusted input (prompt injection): the system prompt says so, and the Python checks are the real guard.

## Conventions

- Keep it standard library only unless the user asks for a dependency.
- Never hardcode or print tokens. Read them from environment variables, and keep them out of logs, commits and screenshots.
- Keep the offline keyword classifier working. It is the default and the fallback for every other classifier, including the LLM step.
- The LLM call uses `urllib`, not an SDK. The Anthropic request must not send `temperature` (the current models reject it with HTTP 400). Do not log the API key or print request headers.
- A rejected LLM call must print the provider's error message after the HTTP status, so the user can see why it fell back. The local model is optional and imported lazily, so the core must never require `transformers` or `torch`.
- Error messages should say what the user should do next (for example which variable is missing).

## Known limitations

- **Hugging Face:** the hosted zero-shot endpoint returns HTTP 402 unless the account has credits. The script falls back to keywords. `--classifier hybrid` or `local` runs a model locally instead, which was only tested with a stub, not a real download.
- **Acknowledge button:** implemented (`--serve`) and covered by mock tests, but not yet exercised by real Slack clicks. The server listens on localhost, so Slack needs a tunnel to reach it.
- **LLM step:** run live by the user against the Anthropic API (`claude-haiku-5-5`) and Slack. The `openai` provider (Ollama and others) is covered only by the demo's mock server.
- **Not run against live services by the author:** the Hugging Face and Slack paths were only exercised through the user's own manual test. Treat the real-service behaviour as lightly tested.
- The model's severity and action text are range-checked, not fact-checked.

## Do not

- Do not remove or reorder the ack-then-commit logic in `deliver`.
- Do not treat an HTTP 200 from Slack as success without checking `ok`.
- Do not commit `ledger.json`, `ack_ledger.json`, tokens, API keys, `__pycache__/` or `.env` files.
- Do not skip `validate_llm_result` or `validate_event`, and do not send the model's raw text to Slack.
