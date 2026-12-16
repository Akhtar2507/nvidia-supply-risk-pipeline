#!/usr/bin/env python3
"""
NVIDIA supply-risk signal pipeline
System 1: Hugging Face (zero-shot classifier) scores supply-chain headlines
System 2: Slack (chat.postMessage) receives structured alerts as JSON

Handshake points implemented here
  1. Outbound auth        : Bearer tokens for HF and Slack
  2. Contract             : canonical JSON schema "nv.supply.signal/v1"
  3. Idempotency          : stable event_id + local ledger; a signal is marked
                            "delivered" ONLY after Slack returns ok:true + ts
  4. Application-level ack: Slack answers HTTP 200 even on failure, so we read
                            the JSON body ({"ok": false, "error": ...})
  5. Rate limiting        : HTTP 429 + Retry-After is honoured
  6. Retry policy         : 5xx / timeouts -> exponential backoff with jitter;
                            auth / channel errors -> fail fast, no retry
  7. Inbound handshake    : verify Slack request signature (HMAC-SHA256,
                            5 minute replay window) for the "Acknowledge" button

Usage
  python supply_signal_pipeline.py --demo          # local mock HF + mock Slack
  python supply_signal_pipeline.py --live          # real HF + Slack (env vars)
Env for --live: HF_TOKEN, SLACK_BOT_TOKEN, SLACK_CHANNEL
Stdlib only.
"""
import argparse, hashlib, hmac, json, os, random, sys, threading, time
import urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

SCHEMA = "nv.supply.signal/v1"
LABELS = [
    "memory shortage or memory price increase",
    "advanced packaging capacity",
    "foundry yield or wafer supply",
    "tariff or export control",
    "demand surge or scalping",
    "not supply related",
]
# category -> (severity weight, recommended action)
PLAYBOOK = {
    LABELS[0]: (0.9, "Lock multi-quarter memory contracts; qualify 2nd source; re-allocate SKUs by revenue per GB"),
    LABELS[1]: (0.8, "Reserve packaging slots early; evaluate alternate OSAT for non-flagship parts"),
    LABELS[2]: (0.8, "Dual-foundry the mid-range parts; gate launch on yield milestone, not a date"),
    LABELS[3]: (0.7, "Pre-position inventory in bonded warehouses; run SKU variants per region"),
    LABELS[4]: (0.5, "Queue/lottery or verified-buyer launch; stagger regional drops"),
    LABELS[5]: (0.0, "No action"),
}
KEYWORDS = {  # offline fallback classifier (no cost, no latency)
    LABELS[0]: ["gddr", "hbm", "dram", "memory"],
    LABELS[1]: ["cowos", "packaging"],
    LABELS[2]: ["yield", "wafer", "8nm", "3nm", "foundry"],
    LABELS[3]: ["tariff", "export", "license", "sanction"],
    LABELS[4]: ["scalper", "sold out", "bots", "demand"],
}

# ----------------------------------------------------------------- System 1
def classify_keyword(text):
    t = text.lower()
    best, hits = LABELS[5], 0
    for label, kws in KEYWORDS.items():
        n = sum(k in t for k in kws)
        if n > hits:
            best, hits = label, n
    return best, min(0.5 + 0.15 * hits, 0.95) if hits else 0.9

def classify_hf(text, base, token, timeout=10):
    """Zero-shot classification via the Hugging Face Inference API.
    Default base for live use (verify against current HF docs):
      https://router.huggingface.co/hf-inference/models/facebook/bart-large-mnli
    """
    body = json.dumps({"inputs": text, "parameters": {"candidate_labels": LABELS}}).encode()
    req = urllib.request.Request(base, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read())
    # Two response shapes exist in the wild: list of {label,score} or {labels,scores}
    if isinstance(data, list):
        top = max(data, key=lambda d: d["score"]); return top["label"], float(top["score"])
    return data["labels"][0], float(data["scores"][0])

def build_event(headline, source, label, score):
    weight, action = PLAYBOOK[label]
    sev = round(weight * score, 2)
    eid = hashlib.sha256(f"{source}|{headline}".encode()).hexdigest()[:16]
    return {
        "schema": SCHEMA, "event_id": eid,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": source, "headline": headline, "category": label,
        "confidence": round(score, 3), "severity": sev,
        "level": "high" if sev >= 0.65 else "medium" if sev >= 0.4 else "low",
        "recommended_action": action,
    }

# ----------------------------------------------------------------- System 2
class Ledger:
    """Delivered-event ledger = our half of the idempotency handshake."""
    def __init__(self, path):
        self.path = path
        self.ids = set(json.load(open(path))) if os.path.exists(path) else set()
    def seen(self, eid): return eid in self.ids
    def commit(self, eid):
        self.ids.add(eid); json.dump(sorted(self.ids), open(self.path, "w"))

class FatalDelivery(Exception): pass
FATAL = {"invalid_auth", "not_authed", "token_revoked", "channel_not_found",
         "not_in_channel", "is_archived", "missing_scope", "invalid_blocks"}

def slack_payload(ev, channel):
    emoji = {"high": ":red_circle:", "medium": ":large_orange_circle:", "low": ":large_green_circle:"}[ev["level"]]
    return {
        "channel": channel,
        "text": f"{emoji} [{ev['level'].upper()}] {ev['category']}: {ev['headline']}",  # notification fallback
        "metadata": {"event_type": "nv_supply_signal",          # machine-readable twin of the message
                     "event_payload": {"event_id": ev["event_id"], "severity": str(ev["severity"])}},
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn",
             "text": f"{emoji} *{ev['level'].upper()}* | {ev['category']}\n>{ev['headline']}"}},
            {"type": "context", "elements": [{"type": "mrkdwn",
             "text": f"severity {ev['severity']} | confidence {ev['confidence']} | `{ev['event_id']}`"}]},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*Action:* {ev['recommended_action']}"}},
            {"type": "actions", "elements": [{"type": "button", "action_id": "ack_signal",
             "text": {"type": "plain_text", "text": "Acknowledge"}, "value": ev["event_id"]}]},
        ],
    }

def deliver(ev, ledger, base, token, channel, max_tries=5, sleep=time.sleep, log=print):
    if ledger.seen(ev["event_id"]):
        log(f"  skip   {ev['event_id']} (already delivered)"); return "duplicate"
    body = json.dumps(slack_payload(ev, channel)).encode()
    for attempt in range(1, max_tries + 1):
        req = urllib.request.Request(f"{base}/api/chat.postMessage", data=body, method="POST", headers={
            "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                resp = json.loads(r.read())
            if resp.get("ok") and resp.get("ts"):            # <- the real ACK
                ledger.commit(ev["event_id"])
                log(f"  ack    {ev['event_id']} ts={resp['ts']} (attempt {attempt})"); return "delivered"
            err = resp.get("error", "unknown")
            if err in FATAL: raise FatalDelivery(err)
            wait = 2 ** attempt                              # e.g. "ratelimited", "internal_error"
            log(f"  retry  {ev['event_id']} slack error={err}, wait {wait}s")
        except urllib.error.HTTPError as e:
            if e.code == 429:                                 # honour server-provided delay
                wait = int(e.headers.get("Retry-After", 2 ** attempt))
                log(f"  retry  {ev['event_id']} 429, Retry-After={wait}s")
            elif 500 <= e.code < 600:
                wait = 2 ** attempt + random.random()
                log(f"  retry  {ev['event_id']} HTTP {e.code}, backoff {wait:.1f}s")
            else:
                raise FatalDelivery(f"HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError):
            # Timeout = UNCERTAIN (Slack may have posted). Production: reconcile via
            # conversations.history using metadata.event_id before re-sending.
            wait = 2 ** attempt + random.random()
            log(f"  retry  {ev['event_id']} network error, backoff {wait:.1f}s")
        sleep(wait)
    return "failed"

def verify_slack_signature(secret, timestamp, raw_body, signature, now=None):
    """Inbound handshake for the Acknowledge button: reject replays and forgeries."""
    if abs((now or time.time()) - int(timestamp)) > 300: return False
    base = f"v0:{timestamp}:{raw_body}".encode()
    mine = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mine, signature)

# ----------------------------------------------------------------- Demo mocks
HEADLINES = [
    ("Samsung warns GDDR7 memory supply constrained through 2027", "demo"),
    ("TSMC weighs 10-20% CoWoS packaging price hike", "demo"),
    ("Rubin wafer starts cut as HBM4 supply falls short", "demo"),
    ("New tariff round could hit imported graphics boards", "demo"),
    ("Retailer says RTX cards sold out in minutes, bots blamed", "demo"),
    ("NVIDIA publishes new driver with DLSS improvements", "demo"),
]
class MockHF(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers["Content-Length"]); req = json.loads(self.rfile.read(n))
        label, score = classify_keyword(req["inputs"])
        rest = [l for l in LABELS if l != label]
        out = {"labels": [label] + rest, "scores": [score] + [0.01] * len(rest)}
        b = json.dumps(out).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

class MockSlack(BaseHTTPRequestHandler):
    posted, calls = [], {}
    def log_message(self, *a): pass
    def _send(self, code, obj, extra=None):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
        for k, v in (extra or {}).items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        n = int(self.headers["Content-Length"]); req = json.loads(self.rfile.read(n))
        if self.headers.get("Authorization") != "Bearer xoxb-demo":
            return self._send(200, {"ok": False, "error": "invalid_auth"})  # Slack-style: HTTP 200, ok:false
        eid = req["metadata"]["event_payload"]["event_id"]
        c = MockSlack.calls[eid] = MockSlack.calls.get(eid, 0) + 1
        idx = len(set(MockSlack.calls))
        if idx == 2 and c == 1: return self._send(429, {"ok": False, "error": "ratelimited"}, {"Retry-After": "1"})
        if idx == 3 and c == 1: return self._send(503, {"ok": False})
        if idx == 4 and c == 1: return self._send(200, {"ok": False, "error": "internal_error"})
        MockSlack.posted.append(req)
        self._send(200, {"ok": True, "channel": req["channel"], "ts": f"{time.time():.6f}"})

def serve(handler):
    s = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start(); return s

# ----------------------------------------------------------------- Runner
def run(mode):
    if mode == "demo":
        hf, sl = serve(MockHF), serve(MockSlack)
        hf_url = f"http://127.0.0.1:{hf.server_port}/"; sl_url = f"http://127.0.0.1:{sl.server_port}"
        hf_tok, sl_tok, chan = "hf_demo", "xoxb-demo", "#nvidia-supply-risk"
        ledger_path = "/tmp/work/ledger_demo.json"
        if os.path.exists(ledger_path): os.remove(ledger_path)
        heads = HEADLINES
    else:
        hf_url = "https://router.huggingface.co/hf-inference/models/facebook/bart-large-mnli"
        sl_url = "https://slack.com"
        hf_tok, sl_tok, chan = os.environ["HF_TOKEN"], os.environ["SLACK_BOT_TOKEN"], os.environ["SLACK_CHANNEL"]
        ledger_path = "ledger.json"
        heads = [(l.strip(), "stdin") for l in sys.stdin if l.strip()]
    ledger = Ledger(ledger_path)

    def pass_once(title):
        print(f"\n== {title}")
        stats = {}
        for text, src in heads:
            try: label, score = classify_hf(text, hf_url, hf_tok)
            except Exception as e:
                label, score = classify_keyword(text); print(f"  hf fallback ({e.__class__.__name__})")
            ev = build_event(text, src, label, score)
            if ev["level"] == "low" and label == LABELS[5]:
                print(f"  drop   {ev['event_id']} not supply related"); stats["dropped"] = stats.get("dropped", 0) + 1; continue
            try: r = deliver(ev, ledger, sl_url, sl_tok, chan, sleep=lambda s: time.sleep(min(s, 1.5)))
            except FatalDelivery as e: r = f"fatal:{e}"
            stats[r] = stats.get(r, 0) + 1
        print("  result:", stats); return stats

    s1 = pass_once("Pass 1 (fault injection: 429, 503, ok:false)")
    s2 = pass_once("Pass 2 (same input; ledger must prevent duplicates)")
    if mode == "demo":
        print("\n== Inbound signature check")
        secret, ts, body = "s3cret", str(int(time.time())), "payload=%7B%22action%22%3A%22ack_signal%22%7D"
        good = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
        print("  valid signature  ->", verify_slack_signature(secret, ts, body, good))
        print("  tampered body    ->", verify_slack_signature(secret, ts, body + "x", good))
        print("  replay (10m old) ->", verify_slack_signature(secret, ts, body, good, now=time.time() + 600))
        print("\n== Sample message JSON that reached 'Slack' (first one)")
        print(json.dumps(MockSlack.posted[0]["metadata"], indent=2))
        print(f"\nTotal messages Slack actually stored: {len(MockSlack.posted)} (expected 5, no duplicates)")
        assert len(MockSlack.posted) == 5 and s2.get("duplicate") == 5, "handshake/idempotency failure"
        print("ALL HANDSHAKE CHECKS PASSED")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--demo", action="store_true"); g.add_argument("--live", action="store_true")
    a = ap.parse_args(); run("demo" if a.demo else "live")
