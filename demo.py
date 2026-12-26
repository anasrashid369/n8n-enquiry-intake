"""Tiny helper for the 2-minute demo. Standard library only.

    python demo.py good        # a normal enquiry
    python demo.py duplicate   # the same enquiry again (email in capitals, phone reformatted)
    python demo.py followup    # the same person asks something NEW -> saved and alerted
    python demo.py bad         # invalid input -> clear errors, nothing stored
    python demo.py outage      # stops Mailpit, submits, shows the lead is kept
    python demo.py replay      # restarts Mailpit, replays failed alerts (twice: second is a no-op)
    python demo.py escalate    # after `outage`: pretend 15 min passed -> one message in the team chat
    python demo.py status      # what is in the database right now
    python demo.py reset       # empty the database and the inbox
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

N8N = "http://localhost:5678/webhook"
MAILPIT = "http://localhost:8025/api/v1"
TEAM_CHAT = "http://localhost:8026"
ESCALATE_AFTER_MINUTES = int(os.environ.get("ESCALATE_AFTER_MINUTES", "15"))
TOKEN = os.environ.get("REPLAY_TOKEN", "local-demo-replay-token")
HERE = os.path.dirname(os.path.abspath(__file__))


def call(url, payload=None, headers=None, method="POST"):
    data = json.dumps(payload).encode() if payload is not None else b""
    req = urllib.request.Request(url, data=data if method == "POST" else None, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, body.decode(errors="replace")


def show(label, result):
    code, body = result
    print(f"\n{label}\n  HTTP {code}\n  {json.dumps(body, ensure_ascii=False)}")


def psql(sql):
    out = subprocess.run(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "intake", "-d", "intake",
                          "-c", sql], cwd=HERE, capture_output=True, text=True)
    print(out.stdout or out.stderr)


def compose(*args):
    subprocess.run(["docker", "compose", *args], cwd=HERE, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


SARAH = {"name": "Sarah Example", "email": "sarah@example.com", "phone": "+44 20 7946 0000",
         "company": "Example Studio Ltd", "service": "Website",
         "message": "We need a new website for our clinic, launching in March."}

cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
if cmd == "good":
    show("New enquiry", call(f"{N8N}/enquiry", SARAH))
elif cmd == "duplicate":
    dup = {**SARAH, "email": "  SARAH@Example.com ", "phone": "02079460000"}
    show("Same enquiry submitted again", call(f"{N8N}/enquiry", dup))
elif cmd == "followup":
    new = {**SARAH, "service": "SEO", "message": "Separate question: can you also help with our SEO?"}
    show("Same person, new question", call(f"{N8N}/enquiry", new))
elif cmd == "bad":
    show("Invalid enquiry", call(f"{N8N}/enquiry", {"name": "", "email": "not-an-email", "message": ""}))
elif cmd == "outage":
    print("Stopping the alert service (Mailpit)...")
    compose("stop", "mailpit")
    lead = {**SARAH, "name": "Omar Example", "email": "omar@example.com", "service": "SEO"}
    show("Enquiry while alerts are down", call(f"{N8N}/enquiry", lead))
elif cmd == "replay":
    print("Starting the alert service again...")
    compose("start", "mailpit")
    time.sleep(3)
    show("Replay without the token", call(f"{N8N}/replay"))
    show("Replay with the token", call(f"{N8N}/replay", headers={"X-Replay-Token": TOKEN}))
    show("Replay again (should do nothing)", call(f"{N8N}/replay", headers={"X-Replay-Token": TOKEN}))
elif cmd == "escalate":
    # Demo shortcut: instead of waiting, make the unsent alerts look older than the threshold.
    print(f"Pretending the failed alerts are {ESCALATE_AFTER_MINUTES + 1} minutes old (demo shortcut)...")
    psql(f"UPDATE enquiries SET created_at = created_at - interval '{ESCALATE_AFTER_MINUTES + 1} minutes' "
         "WHERE alert_status <> 'sent';")
    show("Retry while email is still down (escalation check runs after every retry)",
         call(f"{N8N}/replay", headers={"X-Replay-Token": TOKEN}))
    show("Retry again (no second chat message)", call(f"{N8N}/replay", headers={"X-Replay-Token": TOKEN}))
    print(f"\nTeam chat (stand-in for Slack/Teams): {TEAM_CHAT}")
elif cmd == "status":
    psql("SELECT id, name, email, route, duplicate_count AS dups, alert_status, alert_attempts AS tries "
         "FROM enquiries ORDER BY id;")
    psql("SELECT enquiry_id, left(error, 60) AS error, failed_at FROM alert_failures ORDER BY id;")
    psql("SELECT id, kind, opened_at, notified_at, resolved_at, recovery_notified_at, notify_attempts AS tries, "
         "left(notify_error, 40) AS chat_error FROM escalations ORDER BY id;")
elif cmd == "reset":
    psql("TRUNCATE alert_failures, enquiries, escalations RESTART IDENTITY CASCADE;")
    for url in (f"{MAILPIT}/messages", f"{TEAM_CHAT}/api/messages"):
        try:
            urllib.request.urlopen(urllib.request.Request(url, method="DELETE"), timeout=10)
        except Exception:
            pass
    print("Database, inbox and team chat emptied.")
else:
    print(__doc__)
