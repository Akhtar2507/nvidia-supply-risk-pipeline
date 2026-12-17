"""
Integration: System 2 (Slack) and everything that keeps the handshake reliable.

  Ledger                    remembers delivered event_ids (idempotency)
  slack_payload             builds the Slack message (blocks + machine-readable metadata)
  deliver                   chat.postMessage with the real acknowledgment (ok:true + ts),
                            Retry-After on 429, backoff on 5xx/network, fail fast on auth errors
  verify_slack_signature    inbound check: HMAC-SHA256, 5 minute replay window
  handle_ack, make_ack_handler, serve_acks
                            the Acknowledge button endpoint (--serve)
Standard library only.
"""
import hashlib, hmac, json, os, random, sys, threading, time
import urllib.parse, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer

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

# ----------------------------------------------------------------- Acknowledge button
_ACK_LOCK = threading.Lock()

def handle_ack(payload, action, ledger, log=print, sleep=time.sleep):
    """Runs after we already answered Slack with HTTP 200 (Slack allows ~3 s)."""
    eid = action["value"]
    with _ACK_LOCK:
        if ledger.seen(eid):
            log(f"  ack-click {eid} already acknowledged; ignoring"); return "duplicate"
        who = payload.get("user", {})
        name = who.get("username") or who.get("name") or who.get("id", "someone")
        by = f"<@{who['id']}>" if who.get("id") else name
        blocks = [b for b in payload.get("message", {}).get("blocks", []) if b.get("type") != "actions"]
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
            "text": f":white_check_mark: Acknowledged by {by} at {time.strftime('%H:%M:%S UTC', time.gmtime())}"}]})
        body = json.dumps({"replace_original": True, "blocks": blocks, "text": f"Acknowledged: {eid}"}).encode()
        for attempt in range(1, 4):
            try:
                req = urllib.request.Request(payload["response_url"], data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    if r.status == 200:                       # record only after Slack accepted the update
                        ledger.commit(eid); log(f"  ack-click {eid} acknowledged by {name}"); return "acknowledged"
            except (urllib.error.URLError, TimeoutError) as e:
                log(f"  ack-click {eid} message update failed ({e}); attempt {attempt}")
            sleep(2 ** attempt)
        return "failed"

def make_ack_handler(secret, ledger, log=print):
    class AckHandler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def _reply(self, code):
            self.send_response(code); self.send_header("Content-Length", "0"); self.end_headers()
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8", "replace")
            try:
                ok = verify_slack_signature(secret, self.headers.get("X-Slack-Request-Timestamp", ""),
                                            raw, self.headers.get("X-Slack-Signature", ""))
            except ValueError:
                ok = False
            if not ok: return self._reply(401)
            if self.path != "/slack/interactive": return self._reply(404)
            try:
                payload = json.loads(urllib.parse.parse_qs(raw)["payload"][0])
                action = payload["actions"][0]
                if action.get("action_id") != "ack_signal": raise KeyError("action_id")
                action["value"]; payload["response_url"]
            except (KeyError, IndexError, ValueError):
                return self._reply(400)
            self._reply(200)                                   # handshake: answer first, work after
            threading.Thread(target=handle_ack, args=(payload, action, ledger, log), daemon=True).start()
    return AckHandler

def serve_acks(port):
    secret = os.environ.get("SLACK_SIGNING_SECRET")
    if not secret:
        sys.exit("Set SLACK_SIGNING_SECRET (Slack app > Basic Information > App Credentials > Signing Secret)")
    srv = HTTPServer(("127.0.0.1", port), make_ack_handler(secret, Ledger("ack_ledger.json")))
    print(f"Listening on http://127.0.0.1:{port}/slack/interactive")
    print("Next: expose it over https (for example a tunnel), then in your Slack app open")
    print("Interactivity & Shortcuts, switch it on, and set Request URL to https://<your-tunnel>/slack/interactive")
    srv.serve_forever()
