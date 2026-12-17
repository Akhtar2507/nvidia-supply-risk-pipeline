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
  python supply_signal_pipeline.py --demo                       # local mocks, no accounts needed
  python supply_signal_pipeline.py --live                       # real Slack; keyword classifier
  python supply_signal_pipeline.py --live --classifier llm      # real LLM call -> JSON -> Python validation
  python supply_signal_pipeline.py --live --classifier hybrid   # keywords, then local model for misses
  python supply_signal_pipeline.py --live --classifier hf       # hosted Hugging Face (needs credits)
  python supply_signal_pipeline.py --serve [--port 3000]        # receives the Acknowledge button clicks
Env for --live : SLACK_BOT_TOKEN, SLACK_CHANNEL  (+ HF_TOKEN only for --classifier hf)
Env for llm    : LLM_PROVIDER (openai | anthropic), LLM_API_KEY, optional LLM_URL, LLM_MODEL
Env for --serve: SLACK_SIGNING_SECRET
Core uses the standard library only. The optional local model needs: pip install transformers torch
"""
import argparse, hashlib, hmac, json, os, random, sys, tempfile, threading, time
import urllib.parse, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

from input_validation import read_headlines   # input gate before System 1
from llm_transform import (SCHEMA, LABELS, PLAYBOOK, KEYWORDS, LOCAL_MIN, _LOCAL, classify_keyword, classify_hf,
                           classify_local, classify_hybrid, make_classifier, build_event,
                           classify_llm, llm_config_from_env, LLM_SYSTEM)   # System 1
from output_validation import validate_event, validate_llm_result   # contract check before System 2
from integration import (Ledger, FatalDelivery, FATAL, slack_payload, deliver, verify_slack_signature,
                         handle_ack, make_ack_handler, serve_acks)   # System 2 (Slack)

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

class MockLLM(BaseHTTPRequestHandler):
    """Stands in for an LLM. Speaks both the OpenAI-style and the Anthropic-style API.
    MockLLM.script = replies to give first (to test bad JSON); then it answers sensibly."""
    script, calls, last_request = [], 0, None
    def log_message(self, *a): pass
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        MockLLM.calls += 1; MockLLM.last_request = (self.path, {k.lower(): v for k, v in self.headers.items()}, req)
        user = req["messages"][-1]["content"]
        headline = user.split("Headline: ", 1)[1].split("\n")[0]
        if MockLLM.script:
            text = MockLLM.script.pop(0)
        else:
            label, conf = classify_keyword(headline)
            sev = round(PLAYBOOK[label][0] * conf, 2)
            text = json.dumps({"category": label, "severity": sev, "confidence": conf,
                               "recommended_action": PLAYBOOK[label][1]})
        out = ({"content": [{"type": "text", "text": text}]} if self.path.endswith("/messages")
               else {"choices": [{"message": {"role": "assistant", "content": text}}]})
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

class MockRespURL(BaseHTTPRequestHandler):
    received = []
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers["Content-Length"]); MockRespURL.received.append(json.loads(self.rfile.read(n)))
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")

def post_signed(url, secret, body, ts=None, sign_body=None):
    ts = ts or str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{sign_body or body}".encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body.encode(), method="POST", headers={
        "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig,
        "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r: return r.status
    except urllib.error.HTTPError as e: return e.code

def test_ack_endpoint(msg):
    rs = serve(MockRespURL); secret = "s3cret"
    path = os.path.join(tempfile.gettempdir(), "ack_ledger_demo.json")
    if os.path.exists(path): os.remove(path)
    ack = serve(make_ack_handler(secret, Ledger(path), log=lambda *_: None))
    eid = msg["metadata"]["event_payload"]["event_id"]
    payload = {"type": "block_actions", "user": {"id": "U123", "username": "akhtar"},
               "actions": [{"action_id": "ack_signal", "value": eid}],
               "message": {"blocks": msg["blocks"]},
               "response_url": f"http://127.0.0.1:{rs.server_port}/resp"}
    body = "payload=" + urllib.parse.quote(json.dumps(payload))
    url = f"http://127.0.0.1:{ack.server_port}/slack/interactive"
    r = {"valid click -> HTTP 200": post_signed(url, secret, body) == 200}
    for _ in range(30):
        if MockRespURL.received: break
        time.sleep(0.1)
    upd = MockRespURL.received[0] if MockRespURL.received else {}
    r["message updated once"] = len(MockRespURL.received) == 1
    r["button removed"] = bool(upd) and all(b.get("type") != "actions" for b in upd.get("blocks", []))
    r["shows who acknowledged"] = "U123" in json.dumps(upd)
    time.sleep(0.3)
    r["double click -> HTTP 200"] = post_signed(url, secret, body) == 200
    time.sleep(0.5)
    r["double click ignored"] = len(MockRespURL.received) == 1
    r["tampered body -> HTTP 401"] = post_signed(url, secret, body + "x", sign_body=body) == 401
    r["replayed (10 min old) -> HTTP 401"] = post_signed(url, secret, body, ts=str(int(time.time()) - 600)) == 401
    return r

def serve(handler):
    s = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=s.serve_forever, daemon=True).start(); return s

# ----------------------------------------------------------------- Runner
def run(mode, kind=None):
    if mode == "demo":
        hf, sl, llm_srv = serve(MockHF), serve(MockSlack), serve(MockLLM)
        hf_url = f"http://127.0.0.1:{hf.server_port}/"; sl_url = f"http://127.0.0.1:{sl.server_port}"
        hf_tok, sl_tok, chan = "hf_demo", "xoxb-demo", "#nvidia-supply-risk"
        kind = "llm"                                 # demo runs the LLM step against a mock LLM
        llm_cfg = {"provider": "openai", "url": f"http://127.0.0.1:{llm_srv.server_port}/v1/chat/completions",
                   "model": "mock-llm", "key": ""}
        ledger_path = os.path.join(tempfile.gettempdir(), "ledger_demo.json")
        if os.path.exists(ledger_path): os.remove(ledger_path)
        heads = HEADLINES
    else:
        hf_url = os.environ.get("HF_URL", "https://router.huggingface.co/hf-inference/models/facebook/bart-large-mnli")
        sl_url = "https://slack.com"
        kind = kind or "keywords"
        llm_cfg = None
        if kind == "llm":
            try: llm_cfg = llm_config_from_env()
            except ValueError as e: sys.exit(str(e))
        need = (["SLACK_BOT_TOKEN", "SLACK_CHANNEL"] + (["HF_TOKEN"] if kind == "hf" else [])
                + (["LLM_API_KEY"] if kind == "llm" and llm_cfg["provider"] == "anthropic" else []))
        missing = [k for k in need if not os.environ.get(k)]
        if missing: sys.exit("Set these environment variables first: " + ", ".join(missing))
        hf_tok, sl_tok, chan = os.environ.get("HF_TOKEN", ""), os.environ["SLACK_BOT_TOKEN"], os.environ["SLACK_CHANNEL"]
        ledger_path = "ledger.json"
        heads = read_headlines(sys.stdin)
    ledger = Ledger(ledger_path)
    if mode == "live":
        try:
            req = urllib.request.Request(sl_url + "/api/auth.test", data=b"", method="POST",
                                         headers={"Authorization": f"Bearer {sl_tok}"})
            r = json.loads(urllib.request.urlopen(req, timeout=10).read())
        except Exception as e:
            sys.exit(f"Could not reach Slack: {e}")
        if not r.get("ok"):
            sys.exit(f"Slack rejected the token ({r.get('error')}). Re-copy the Bot User OAuth Token "
                     f"(starts with xoxb-, no spaces or quotes) and export SLACK_BOT_TOKEN again.")
        print(f"Slack OK: bot '{r.get('user')}' in workspace '{r.get('team')}'")

    classify = make_classifier(kind, hf_url, hf_tok, llm_cfg, validate_llm_result)

    def pass_once(title):
        print(f"\n== {title}")
        stats = {}
        for text, src in heads:
            res = classify(text)
            label, score = res[0], res[1]
            ev = build_event(text, src, label, score, llm=res[2] if len(res) > 2 else None)
            problems = validate_event(ev)
            if problems:
                print(f"  reject {ev.get('event_id', '?')} breaks the contract: " + "; ".join(problems))
                stats["invalid"] = stats.get("invalid", 0) + 1; continue
            if ev["level"] == "low" and label == LABELS[5]:
                print(f"  drop   {ev['event_id']} not supply related"); stats["dropped"] = stats.get("dropped", 0) + 1; continue
            try: r = deliver(ev, ledger, sl_url, sl_tok, chan, sleep=lambda s: time.sleep(min(s, 1.5)))
            except FatalDelivery as e: r = f"fatal:{e}"
            stats[r] = stats.get(r, 0) + 1
        print("  result:", stats); return stats

    if mode == "live":
        pass_once("Live run"); return
    s1 = pass_once("Pass 1 (fault injection: 429, 503, ok:false)")
    s2 = pass_once("Pass 2 (same input; ledger must prevent duplicates)")
    if mode == "demo":
        print("\n== Inbound signature check")
        secret, ts, body = "s3cret", str(int(time.time())), "payload=%7B%22action%22%3A%22ack_signal%22%7D"
        good = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
        print("  valid signature  ->", verify_slack_signature(secret, ts, body, good))
        print("  tampered body    ->", verify_slack_signature(secret, ts, body + "x", good))
        print("  replay (10m old) ->", verify_slack_signature(secret, ts, body, good, now=time.time() + 600))
        print("\n== Local-model hybrid (stub model, no download)")
        calls = []
        def stub(text): calls.append(text); return LABELS[2], 0.88
        _LOCAL["disabled"] = False
        miss = classify_hybrid("Samsung fab struggles to ship enough good dies", stub, log=lambda *_: None)
        hit = classify_hybrid("TSMC raises CoWoS packaging prices", stub, log=lambda *_: None)
        print(f"  keyword miss -> model decides : {miss[0]}")
        print(f"  keyword hit  -> model skipped : {hit[0]} (model calls so far: {len(calls)})")
        assert miss[0] == LABELS[2] and hit[0] == LABELS[1] and len(calls) == 1, "hybrid classifier failure"
        import types
        fake = types.ModuleType("transformers")
        fake.pipeline = lambda task, model: (lambda text, candidate_labels: {
            "labels": candidate_labels[::-1], "scores": [0.9] + [0.02] * (len(candidate_labels) - 1)})
        old = sys.modules.get("transformers"); sys.modules["transformers"] = fake; _LOCAL["pipe"] = None
        try: lab, sc = classify_local("anything")
        finally:
            _LOCAL["pipe"] = None
            if old is None: del sys.modules["transformers"]
            else: sys.modules["transformers"] = old
        print(f"  local wrapper reads model output: {lab!r} ({sc})")
        assert lab == LABELS[-1] and sc == 0.9, "local wrapper failure"

        print("\n== Acknowledge button endpoint (signed requests)")
        acks = test_ack_endpoint(MockSlack.posted[0])
        for k, v in acks.items(): print(f"  {'PASS' if v else 'FAIL'}  {k}")
        assert all(acks.values()), "acknowledge endpoint failure"

        print("\n== LLM step: one call, JSON back, validated in Python")
        base = f"http://127.0.0.1:{llm_srv.server_port}"
        cfg = dict(llm_cfg)
        h = "TSMC raises CoWoS packaging prices"
        MockLLM.script, MockLLM.calls = [], 0
        cat, conf, extra = classify_llm(h, cfg, validate_llm_result, log=lambda *_: None)
        print(f"  valid JSON         -> {cat} | severity {extra['severity']} | confidence {conf}")
        assert cat == LABELS[1] and MockLLM.calls == 1, "llm step failure"
        sent = MockLLM.last_request[2]
        assert sent["messages"][0]["role"] == "system" and sent["messages"][0]["content"] == LLM_SYSTEM
        MockLLM.script = ['Sure! Here you go:\n```json\n' + json.dumps({"category": LABELS[1], "severity": 0.6,
            "confidence": 0.8, "recommended_action": "Reserve packaging slots"}) + '\n```']
        cat, conf, extra = classify_llm(h, cfg, validate_llm_result, log=lambda *_: None)
        print(f"  JSON inside fences -> {cat} (parsed)")
        MockLLM.script, MockLLM.calls = ["I think this is about packaging."], 0
        cat, _, _ = classify_llm(h, cfg, validate_llm_result, log=lambda *_: None)
        print(f"  prose, then retry  -> {cat} after {MockLLM.calls} calls")
        assert MockLLM.calls == 2, "retry failure"
        bad = json.dumps({"category": "made up", "severity": 7, "confidence": "high", "recommended_action": ""})
        MockLLM.script, MockLLM.calls = [bad, bad], 0
        try: classify_llm(h, cfg, validate_llm_result, log=lambda *_: None); raise AssertionError("bad JSON accepted")
        except RuntimeError: print("  invalid values x2  -> rejected, never reaches Slack")
        MockLLM.script = [bad, bad]
        fb = make_classifier("llm", "", "", cfg, validate_llm_result)(h)
        print(f"  fallback           -> keyword classifier used: {fb[0]}")
        assert fb[0] == LABELS[1], "fallback failure"
        acfg = {"provider": "anthropic", "url": base + "/v1/messages", "model": "claude-haiku-5-5", "key": "k"}
        MockLLM.script = []
        cat, _, extra = classify_llm(h, acfg, validate_llm_result, log=lambda *_: None)
        path, hdrs, _ = MockLLM.last_request
        assert path == "/v1/messages" and hdrs.get("x-api-key") == "k" and cat == LABELS[1], "anthropic format failure"
        print("  Anthropic format   -> OK")
        ev = build_event(h, "demo", cat, 0.8, llm=extra)
        assert validate_event(ev) == [], "event from LLM must satisfy the contract"
        print("  LLM result -> event -> contract check: valid")
        assert validate_llm_result({"category": LABELS[0], "severity": True, "confidence": 0.5, "recommended_action": "x"}), "bool accepted"

        print("\n== Output validation (contract check)")
        good_ev = build_event("TSMC raises CoWoS packaging prices", "demo", *classify_keyword("TSMC raises CoWoS packaging prices"))
        bad_ev = dict(good_ev, severity=1.7, category="made up", level="low")
        print("  good event ->", validate_event(good_ev) or "valid")
        print("  bad event  ->", validate_event(bad_ev))
        assert validate_event(good_ev) == [] and len(validate_event(bad_ev)) == 3, "validator failure"
        no_head = {k: v for k, v in good_ev.items() if k != "headline"}
        assert validate_event(no_head) == ["missing field: headline"], "validator failure"

        print("\n== Sample message JSON that reached 'Slack' (first one)")
        print(json.dumps(MockSlack.posted[0]["metadata"], indent=2))
        print(f"\nTotal messages Slack actually stored: {len(MockSlack.posted)} (expected 5, no duplicates)")
        assert len(MockSlack.posted) == 5 and s2.get("duplicate") == 5, "handshake/idempotency failure"
        print("ALL HANDSHAKE CHECKS PASSED")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--demo", action="store_true"); g.add_argument("--live", action="store_true")
    g.add_argument("--serve", action="store_true", help="receive Acknowledge button clicks from Slack")
    ap.add_argument("--classifier", choices=["keywords", "hybrid", "local", "hf", "llm"], default=None,
                    help="live mode only. keywords (default) | llm (real LLM call, JSON, validated) | hybrid (keywords, then local model for misses) | local | hf")
    ap.add_argument("--port", type=int, default=3000, help="--serve only")
    a = ap.parse_args()
    if a.serve: serve_acks(a.port)
    else: run("demo" if a.demo else "live", a.classifier)
