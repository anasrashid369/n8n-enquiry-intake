"""Stand-in for a Slack/Teams "incoming webhook", for the local demo only.

n8n posts escalation messages here exactly as it would post to a real Slack
incoming-webhook URL: POST <url> with a JSON body like {"text": "..."}.
This receiver keeps them in memory so you (and the tests) can see them.

    POST   /hooks/<name>    receive a message (answers "ok", like Slack)
    GET    /                a plain page listing what was received (refreshes itself)
    GET    /api/messages    the same, as JSON
    DELETE /api/messages    forget everything (used by the tests and `demo.py reset`)

Standard library only. Messages are lost when the container restarts.
"""
import html
import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 64 * 1024
messages = []
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if not self.path.startswith("/hooks/"):
            return self._send(404, '{"error":"not found"}')
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self._send(413, '{"error":"too large"}')
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            return self._send(400, "invalid_payload", "text/plain")
        with lock:
            messages.append({
                "channel": self.path[len("/hooks/"):],
                "received_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "text": payload.get("text", "") if isinstance(payload, dict) else "",
                "payload": payload,
            })
        self._send(200, "ok", "text/plain")

    def do_GET(self):
        with lock:
            snapshot = list(messages)
        if self.path == "/api/messages":
            return self._send(200, json.dumps(snapshot))
        if self.path in ("/", "/index.html"):
            items = "".join(
                f"<li><b>#{html.escape(m['channel'])}</b> <small>{html.escape(m['received_at'])}</small>"
                f"<pre>{html.escape(m['text'])}</pre></li>" for m in reversed(snapshot)
            ) or "<li>No messages yet.</li>"
            page = ("<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5>"
                    "<title>Team chat (local stand-in)</title>"
                    "<body style='font:15px system-ui;max-width:760px;margin:32px auto'>"
                    "<h1>Team chat (local stand-in for Slack/Teams)</h1>"
                    "<p>Messages n8n posted to the escalation webhook. This page refreshes every 5 s.</p>"
                    f"<ul style='list-style:none;padding:0'>{items}</ul>")
            return self._send(200, page, "text/html")
        if self.path == "/healthz":
            return self._send(200, "ok", "text/plain")
        self._send(404, '{"error":"not found"}')

    def do_DELETE(self):
        if self.path != "/api/messages":
            return self._send(404, '{"error":"not found"}')
        with lock:
            messages.clear()
        self._send(200, '{"deleted":true}')

    def log_message(self, fmt, *args):  # one short line per request in `docker compose logs`
        print(f"[team-chat] {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}", flush=True)


if __name__ == "__main__":
    print("[team-chat] listening on :8026", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8026), Handler).serve_forever()
