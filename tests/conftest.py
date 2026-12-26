"""Shared helpers for the end-to-end tests.

The tests talk to the running stack exactly as a website would (HTTP POST to the
n8n webhook), then check the real outcome in Postgres and in the Mailpit inbox.
"""
import os
import pathlib
import subprocess
import time

import psycopg
import pytest
import requests

ROOT = pathlib.Path(__file__).resolve().parents[1]
N8N = os.environ.get("N8N_URL", "http://localhost:5678")
MAILPIT = os.environ.get("MAILPIT_URL", "http://localhost:8025")
TEAM_CHAT = os.environ.get("TEAM_CHAT_URL", "http://localhost:8026")
ESCALATE_AFTER_MINUTES = int(os.environ.get("ESCALATE_AFTER_MINUTES", "15"))
MAX_ALERT_ATTEMPTS = int(os.environ.get("MAX_ALERT_ATTEMPTS", "12"))
REPLAY_TOKEN = os.environ.get("REPLAY_TOKEN", "local-demo-replay-token")
PG_DSN = (
    "host=127.0.0.1 port=55432 dbname=intake user=intake "
    f"password={os.environ.get('POSTGRES_PASSWORD', 'intake-demo-password')}"
)


def post_enquiry(payload, timeout=30):
    return requests.post(f"{N8N}/webhook/enquiry", json=payload, timeout=timeout)


def replay(token=REPLAY_TOKEN, timeout=60, body=None):
    headers = {"X-Replay-Token": token} if token is not None else {}
    return requests.post(f"{N8N}/webhook/replay", headers=headers, json=body, timeout=timeout)


def db_rows(sql, params=None):
    with psycopg.connect(PG_DSN) as conn, conn.cursor() as cur:
        cur.execute(sql, params or ())
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def mails():
    r = requests.get(f"{MAILPIT}/api/v1/messages", timeout=10)
    r.raise_for_status()
    return r.json().get("messages", [])


def wait_for_mail_count(n, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = mails()
        if len(found) >= n:
            return found
        time.sleep(0.3)
    return mails()


def mail_detail(message_id):
    r = requests.get(f"{MAILPIT}/api/v1/message/{message_id}", timeout=10)
    r.raise_for_status()
    return r.json()


def compose(*args):
    subprocess.run(["docker", "compose", *args], cwd=ROOT, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def chat_messages():
    r = requests.get(f"{TEAM_CHAT}/api/messages", timeout=10)
    r.raise_for_status()
    return r.json()


def wait_for_http(url, timeout=60, ok=lambda r: r.ok, method="GET", **kw):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if ok(requests.request(method, url, timeout=5, **kw)):
                return
        except requests.RequestException:
            pass
        time.sleep(1)
    raise RuntimeError(f"{url} did not come back within {timeout} s")


def wait_for_team_chat(timeout=30):
    wait_for_http(f"{TEAM_CHAT}/healthz", timeout)


def wait_for_intake(timeout=300):
    """n8n is back when the intake webhook answers an empty POST with 422."""
    wait_for_http(f"{N8N}/webhook/enquiry", timeout, ok=lambda r: r.status_code == 422,
                  method="POST", json={})


def wait_for_mailpit(timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if requests.get(f"{MAILPIT}/api/v1/info", timeout=2).ok:
                time.sleep(1)  # let the SMTP listener settle as well
                return
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise RuntimeError("Mailpit did not come back")


@pytest.fixture(autouse=True)
def clean_state():
    """Every test starts with an empty database and an empty inbox."""
    with psycopg.connect(PG_DSN) as conn:
        conn.execute("TRUNCATE alert_failures, enquiries, escalations RESTART IDENTITY CASCADE")
    requests.delete(f"{MAILPIT}/api/v1/messages", timeout=10)
    requests.delete(f"{TEAM_CHAT}/api/messages", timeout=10)
    yield


def enquiry(**overrides):
    base = {
        "name": "Sarah Example",
        "email": "sarah@example.com",
        "phone": "+44 20 7946 0000",
        "company": "Example Studio Ltd",
        "service": "Website",
        "message": "We need a new website for our clinic, launching in March.",
    }
    base.update(overrides)
    return base
