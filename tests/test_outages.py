"""Six cases that really break part of the system (they stop or reconfigure containers).

12  n8n is down while visitors use the real form in a headless browser.
13  Email stays down: a second channel tells the team once (even with overlapping retries),
    then says it recovered.
14  Email AND the chat channel are down: the escalation waits and is sent once.
15  Configuration guard: bad escalation settings stop n8n from starting (no silent misconfiguration).
16  Browser storage is blocked: the form still sends, and still retries while the page is open.
17  One alert can never be delivered (its team address is rejected): retries stop at the limit,
    a person is told once, the incident ends, and a later real outage is announced again.

Every outage is undone in a `finally`, so a failing test still leaves the stack healthy.
"""
import concurrent.futures
import os
import re
import subprocess
import time

import pytest
from playwright.sync_api import expect, sync_playwright

from conftest import (ESCALATE_AFTER_MINUTES, MAX_ALERT_ATTEMPTS, ROOT, chat_messages, compose, db_rows, enquiry,
                      mails, post_enquiry, replay, wait_for_intake, wait_for_mail_count,
                      wait_for_mailpit, wait_for_team_chat, PG_DSN)
import psycopg

FORM = (ROOT / "form" / "index.html").as_uri()
OUTBOX_JS = "JSON.parse(localStorage.getItem('enquiry-outbox-v1') || '[]')"


class Outage:
    """Stop one container now; restore() starts it again and waits until it works."""

    def __init__(self, service, wait):
        self.service, self.wait = service, wait

    def stop(self):
        compose("stop", self.service)

    def restore(self):
        compose("start", self.service)   # harmless if it is already running
        self.wait()


def _outage(service, wait):
    o = Outage(service, wait)
    try:
        yield o
    finally:
        o.restore()                      # always, even when the test failed


@pytest.fixture
def n8n_outage():
    yield from _outage("n8n", wait_for_intake)


@pytest.fixture
def mailpit_down():
    o = Outage("mailpit", wait_for_mailpit)
    o.stop()
    try:
        yield o
    finally:
        o.restore()


@pytest.fixture
def team_chat_down():
    o = Outage("team-chat", wait_for_team_chat)
    o.stop()
    try:
        yield o
    finally:
        o.restore()


@pytest.fixture(scope="module")
def browser():
    # Default: Playwright's own Chromium (`python -m playwright install chromium`).
    # PLAYWRIGHT_CHANNEL=chrome or msedge uses a browser already installed instead.
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, channel=os.environ.get("PLAYWRIGHT_CHANNEL") or None)
        try:
            yield b
        finally:
            b.close()


def fill_form(page, data):
    page.goto(FORM)
    for field in ("name", "email", "phone", "company", "message"):
        page.fill(f"#{field}", data[field])
    page.select_option("#service", data["service"])
    page.click("button[type=submit]")


def backdate_enquiries():
    """Make every enquiry look older than the escalation threshold (instead of waiting 15 min)."""
    with psycopg.connect(PG_DSN) as conn:
        conn.execute("UPDATE enquiries SET created_at = created_at - make_interval(mins => %s)",
                     (ESCALATE_AFTER_MINUTES + 1,))


# 12 ─ n8n is down. Three visitors use the real form in a browser:
#      A keeps the page open, B closes it and comes back later, C closes it and never returns.
#      A's first successful resend is saved but its answer is "lost" on the way back, so A
#      sends it again: the database merge must turn that into a duplicate, not a second lead.
def test_12_n8n_down_form_keeps_the_enquiry_and_delivers_it_once(browser, n8n_outage):
    n8n_outage.stop()
    a, b, c = browser.new_context(), browser.new_context(), browser.new_context()
    try:
        page_a = a.new_page()
        lost = {"done": False, "seen": []}

        def lose_first_answer(route):
            try:
                resp = route.fetch()
            except Exception as e:
                lost["seen"].append(type(e).__name__)
                return route.abort()          # n8n unreachable: the browser sees a network error
            lost["seen"].append(resp.status)
            if resp.status in (200, 201, 202) and not lost["done"]:
                lost["done"] = True
                return route.abort()          # saved on the server, but the browser never hears back
            route.fulfill(response=resp)

        page_a.route("**/webhook/enquiry", lose_first_answer)
        fill_form(page_a, enquiry(name="Visitor A", email="kept-open@example.com"))
        result_a = page_a.locator("#result")
        expect(result_a).to_contain_text("saved in this browser", timeout=45_000)
        expect(page_a.locator("#fallback-email")).to_have_attribute(
            "href", re.compile(r"^mailto:hello@studio\.example\?subject="))
        assert len(page_a.evaluate(OUTBOX_JS)) == 1

        page_b = b.new_page()
        fill_form(page_b, enquiry(name="Visitor B", email="came-back@example.com", service="SEO",
                                  message="Can you help with SEO for our shop?"))
        expect(page_b.locator("#result")).to_contain_text("saved in this browser", timeout=45_000)
        page_b.close()

        page_c = c.new_page()
        fill_form(page_c, enquiry(name="Visitor C", email="never-back@example.com", service="Support",
                                  message="Our site is slow, can you look?"))
        expect(page_c.locator("#result")).to_contain_text("saved in this browser", timeout=45_000)
        c.close()                             # this browser never comes back

        assert db_rows("SELECT id FROM enquiries") == []   # nothing reached the system yet

        n8n_outage.restore()                  # n8n back; A's open page retries by itself
        expect(result_a).to_contain_text("has now been delivered", timeout=120_000)
        assert lost["done"], "the lost-answer case was not exercised"
        assert page_a.evaluate(OUTBOX_JS) == []

        page_b2 = b.new_page()                # B opens the site again
        page_b2.goto(FORM)
        expect(page_b2.locator("#result")).to_contain_text("has now been delivered", timeout=60_000)
        assert page_b2.evaluate(OUTBOX_JS) == []
    finally:
        a.close()
        b.close()

    rows = db_rows("SELECT email, source, duplicate_count, alert_status, alert_attempts "
                   "FROM enquiries ORDER BY email")
    assert [r["email"] for r in rows] == ["came-back@example.com", "kept-open@example.com"]
    assert all(r["alert_status"] == "sent" and r["alert_attempts"] == 1 for r in rows), rows
    assert all(r["source"] == "website (sent late from browser)" for r in rows), rows
    by_email = {r["email"]: r for r in rows}
    # A's resend after the lost answer was merged (at least once; see lost["seen"] for what arrived).
    assert by_email["kept-open@example.com"]["duplicate_count"] >= 1, lost["seen"]
    assert by_email["came-back@example.com"]["duplicate_count"] == 0

    inbox = wait_for_mail_count(2)
    assert sorted(m["To"][0]["Address"] for m in inbox) == ["seo-team@studio.example",
                                                            "web-team@studio.example"]
    assert len(wait_for_mail_count(3, timeout=5)) == 2                  # and no third alert
    # Visitor C's enquiry is lost: the honest limit of a browser-side queue.
    assert "never-back@example.com" not in [r["email"] for r in rows]


# 13 ─ Email stays down. Under the threshold nobody is bothered; past it, the team chat gets
#      ONE message however often the retry runs; when email works again, ONE "recovered" note.
def test_13_email_stays_down_team_chat_is_told_once_then_told_it_recovered(mailpit_down):
    r = post_enquiry(enquiry(email="stuck@example.com"))
    assert r.status_code == 202, r.text

    first = replay()
    assert first.status_code == 200, first.text
    assert first.json()["escalation"] == "none"            # failing for less than the threshold
    assert chat_messages() == []

    backdate_enquiries()
    assert replay().status_code == 200
    # The retry keeps running, sometimes overlapping a manual replay. While one replay is
    # mid-send, the other must not mistake "being sent" for "recovered".
    for _ in range(3):
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            assert all(x.status_code == 200 for x in pool.map(lambda _: replay(), range(3)))
    msgs = chat_messages()
    assert len(msgs) == 1, msgs
    text = msgs[0]["text"]
    assert f"1 enquiry has not reached the team inbox for over {ESCALATE_AFTER_MINUTES} minutes" in text
    assert "Last error" in text
    assert "stuck@example.com" not in text and "Sarah" not in text   # no personal data in chat

    esc = db_rows("SELECT * FROM escalations")
    assert len(esc) == 1 and esc[0]["notified_at"] and esc[0]["resolved_at"] is None
    row = db_rows("SELECT alert_status FROM enquiries")[0]
    assert row["alert_status"] == "failed"                  # the lead itself is safe

    mailpit_down.restore()
    assert replay().status_code == 200
    assert len(wait_for_mail_count(1)) == 1
    msgs = chat_messages()
    assert len(msgs) == 2 and "delivered again" in msgs[1]["text"], msgs

    assert replay().json()["escalation"] == "none"          # nothing more to say
    assert len(chat_messages()) == 2 and len(mails()) == 1
    esc = db_rows("SELECT * FROM escalations")
    assert len(esc) == 1 and esc[0]["resolved_at"] and esc[0]["recovery_notified_at"]


# 14 ─ Email and the chat channel are both down. The failed chat post is recorded and
#      retried on the next check; when the channel is back, exactly one message arrives.
def test_14_chat_channel_also_down_escalation_is_retried_and_sent_once(mailpit_down, team_chat_down):
    assert post_enquiry(enquiry(email="double-outage@example.com")).status_code == 202
    backdate_enquiries()

    r = replay()
    assert r.status_code == 200, r.text
    esc = db_rows("SELECT * FROM escalations")
    assert len(esc) == 1 and esc[0]["notified_at"] is None and esc[0]["notify_error"], esc
    assert esc[0]["claimed_at"] is None                     # released, so it will be retried

    team_chat_down.restore()
    for _ in range(2):
        assert replay().status_code == 200
    msgs = chat_messages()
    assert len(msgs) == 1 and "not reached the team inbox" in msgs[0]["text"], msgs
    esc = db_rows("SELECT * FROM escalations")
    assert esc[0]["notified_at"] and esc[0]["notify_error"] is None and esc[0]["notify_attempts"] >= 2
    assert db_rows("SELECT alert_status FROM enquiries")[0]["alert_status"] == "failed"


# 15 ─ A typo in the escalation settings must stop start-up loudly, not run without a second
#      channel. Runs the seed script's checks in a throwaway container (the live n8n is untouched).
@pytest.mark.parametrize("minutes,url,attempts,expected", [
    ("15m", "http://team-chat:8026/hooks/x", "12", "ESCALATE_AFTER_MINUTES must be a whole number"),
    ("15", "team-chat:8026/hooks/x", "12", "must start with http:// or https://"),
    ("15", 'http://x/"bad', "12", "must not contain quotes"),
    ("15", "http://team-chat:8026/hooks/x", "0", "MAX_ALERT_ATTEMPTS must be a whole number"),
])
def test_15_bad_escalation_settings_stop_start_up(minutes, url, attempts, expected):
    out = subprocess.run(
        ["docker", "compose", "run", "--rm", "--no-deps", "-T",
         "-e", f"ESCALATE_AFTER_MINUTES={minutes}", "-e", f"ESCALATION_WEBHOOK_URL={url}",
         "-e", f"MAX_ALERT_ATTEMPTS={attempts}", "n8n"],
        cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode != 0
    assert expected in out.stdout + out.stderr


# 16 ─ The visitor's browser blocks storage (e.g. "block all site data"). The form must still
#      send the enquiry, and while n8n is down it must keep it in memory and retry while the
#      page stays open, saying so honestly.
BLOCK_STORAGE = ("Object.defineProperty(window, 'localStorage', "
                 "{ configurable: true, get() { throw new DOMException('blocked', 'SecurityError'); } });")


def test_16_storage_blocked_form_still_delivers(browser, n8n_outage):
    ctx = browser.new_context()
    ctx.add_init_script(BLOCK_STORAGE)
    try:
        page = ctx.new_page()
        page.goto(FORM)
        assert page.evaluate("(() => { try { localStorage; return 'open'; } catch (e) { return 'blocked'; } })()") == "blocked"

        # n8n up: delivered straight away (the old form did this; the outbox must not break it).
        fill_form(page, enquiry(name="Blocked Up", email="blocked-up@example.com"))
        expect(page.locator("#result")).to_contain_text("received", timeout=45_000)

        # n8n down: kept in memory, honest message, delivered once n8n is back.
        n8n_outage.stop()
        fill_form(page, enquiry(name="Blocked Down", email="blocked-down@example.com", service="SEO",
                                message="Storage blocked and n8n down."))
        expect(page.locator("#result")).to_contain_text("keep this page open", timeout=45_000)
        assert db_rows("SELECT id FROM enquiries WHERE email = 'blocked-down@example.com'") == []
        n8n_outage.restore()
        expect(page.locator("#result")).to_contain_text("has now been delivered", timeout=120_000)
    finally:
        ctx.close()

    rows = db_rows("SELECT email, alert_status, alert_attempts FROM enquiries ORDER BY email")
    assert [r["email"] for r in rows] == ["blocked-down@example.com", "blocked-up@example.com"]
    assert all(r["alert_status"] == "sent" and r["alert_attempts"] == 1 for r in rows), rows
    assert len(wait_for_mail_count(2)) == 2


# 17 ─ One alert can NEVER be delivered: its team inbox (support@) is rejected by the mail
#      server for good, like a mistyped or deleted mailbox, while every other team's alerts work.
#      Before decision 15 this kept the incident open for ever, retried without limit, and hid
#      the next real outage. Now: retries stop at MAX_ALERT_ATTEMPTS (all real replays, no
#      counter edits), the team chat is told once, the incident ends, a NEW outage is announced
#      again, and a person can retry the set-aside alert on purpose once the address is fixed.
REJECTED_INBOX = "support@studio.example"
ALL_INBOXES_BUT_SUPPORT = r"^(web-team|seo-team|hello)@studio\.example$"


def recreate_mailpit(allowed_recipients=""):
    """Restart Mailpit with a recipient allow-list ('' = accept everyone, the normal setting)."""
    env = {**os.environ, "MAILPIT_ALLOWED_RECIPIENTS": allowed_recipients}
    subprocess.run(["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "--wait", "mailpit"],
                   cwd=ROOT, env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for_mailpit()


@pytest.fixture
def mailpit_rejects_support():
    recreate_mailpit(ALL_INBOXES_BUT_SUPPORT)
    try:
        yield
    finally:
        recreate_mailpit("")             # always back to accepting everyone


def chat_count_settles_at(n, timeout=30):
    """Wait until the team chat holds n messages, then check that no extra one follows.
    Used where the demo's live 5-minute auto-retry may be the run that posts the message."""
    deadline = time.time() + timeout
    while time.time() < deadline and len(chat_messages()) < n:
        time.sleep(0.5)
    time.sleep(3)
    return len(chat_messages()) == n


def mails_to(address):
    return [m for m in mails() if m["To"][0]["Address"] == address]


def test_17_undeliverable_alert_gives_up_once_and_later_outages_are_announced(mailpit_rejects_support):
    assert MAX_ALERT_ATTEMPTS >= 3, "this test needs a retry limit of at least 3"
    personal = ["wrong-inbox@example.com", "Dana Example", "sarah@example.com", "Sarah", "new-outage@example.com"]

    # Mail works, except that one team address is refused for good.
    r = post_enquiry(enquiry(name="Dana Example", email="wrong-inbox@example.com", service="Support",
                             message="Our booking page shows an error."))
    assert r.status_code == 202, r.text                                  # saved, alert failed
    assert post_enquiry(enquiry()).status_code == 201                    # web team alert still works
    assert len(mails_to("web-team@studio.example")) == 1
    stuck = db_rows("SELECT id, alert_status, last_error FROM enquiries WHERE route = 'support'")[0]
    assert stuck["alert_status"] == "failed" and stuck["last_error"], stuck

    backdate_enquiries()
    replay()                                                             # attempt 2: incident opens
    assert chat_count_settles_at(1), [m["text"] for m in chat_messages()]

    # Attempts 3 .. MAX, each a real replay against the real (rejecting) mail server. The demo's
    # own 5-minute auto-retry is live during the suite and may add an attempt in between, so the
    # loop follows the attempt count in the database instead of counting its own calls; the
    # checks after the loop are exact (MAX attempts, MAX recorded failures, 3 chat messages).
    for _ in range(MAX_ALERT_ATTEMPTS):
        if db_rows("SELECT alert_status FROM enquiries WHERE id = %s", (stuck["id"],))[0]["alert_status"] == "given_up":
            break
        before = db_rows("SELECT alert_attempts FROM enquiries WHERE id = %s", (stuck["id"],))[0]["alert_attempts"]
        body = replay().json()
        assert body["sent"] == 0 and body["given_up"] in (0, 1), (before, body)
        if body["given_up"] == 0:
            assert body["replayed"] in (0, 1) and body["escalation"] == "none", (before, body)
    else:
        raise AssertionError("the alert was never set aside")

    assert chat_count_settles_at(3), [m["text"] for m in chat_messages()]
    msgs = [m["text"] for m in chat_messages()]
    # Both were due in the same check. n8n posts them 1 s apart, given-up notice first; the test
    # does not rely on arrival order (n8n's HTTP node doesn't wait for one post before the next).
    notice = [t for t in msgs[1:] if "could not be delivered after" in t]
    closing = [t for t in msgs[1:] if "No enquiry alert is waiting for a retry" in t]
    assert len(notice) == 1 and len(closing) == 1, msgs
    assert f"1 enquiry alert could not be delivered after {MAX_ALERT_ATTEMPTS} attempts" in notice[0]
    assert "check the team address" in notice[0] and "Last error" in notice[0]
    assert "1 could not be delivered" in closing[0]
    row = db_rows("SELECT alert_status, alert_attempts, gave_up_at, last_error FROM enquiries "
                  "WHERE id = %s", (stuck["id"],))[0]
    assert row["alert_status"] == "given_up" and row["alert_attempts"] == MAX_ALERT_ATTEMPTS, row
    assert row["gave_up_at"] and row["last_error"]
    assert db_rows("SELECT count(*) AS n FROM alert_failures WHERE enquiry_id = %s",
                   (stuck["id"],))[0]["n"] == MAX_ALERT_ATTEMPTS        # every attempt recorded

    # The limit holds: further retries leave it alone and say nothing more.
    for _ in range(2):
        body = replay().json()
        assert body["replayed"] == 0 and body["escalation"] == "none", body
    assert len(chat_messages()) == 3
    assert db_rows("SELECT alert_attempts FROM enquiries WHERE id = %s",
                   (stuck["id"],))[0]["alert_attempts"] == MAX_ALERT_ATTEMPTS

    # A NEW real outage afterwards: the mail server stops completely.
    compose("stop", "mailpit")
    assert post_enquiry(enquiry(name="New Outage", email="new-outage@example.com", service="SEO",
                                message="Can you help with SEO?")).status_code == 202
    assert replay().json()["escalation"] == "none"                      # under the threshold
    backdate_enquiries()
    replay()
    for _ in range(2):                                                   # overlapping replays
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            assert all(x.status_code == 200 for x in pool.map(lambda _: replay(), range(3)))
    assert chat_count_settles_at(4), [m["text"] for m in chat_messages()]
    msgs = [m["text"] for m in chat_messages()]
    assert "1 enquiry has not reached the team inbox" in msgs[3]        # the given-up one isn't counted

    compose("start", "mailpit")                                          # same settings: support@ still refused
    wait_for_mailpit()
    replay()
    assert chat_count_settles_at(5), [m["text"] for m in chat_messages()]
    msgs = [m["text"] for m in chat_messages()]
    assert "Every waiting alert has now been sent" in msgs[4], msgs
    assert len(mails_to("seo-team@studio.example")) == 1

    esc = db_rows("SELECT kind, notified_at, resolved_at, recovery_notified_at, given_up_count "
                  "FROM escalations ORDER BY id")
    assert [e["kind"] for e in esc] == ["outage", "given_up", "outage"], esc
    assert all(e["notified_at"] and e["resolved_at"] for e in esc), esc
    assert esc[0]["recovery_notified_at"] and esc[0]["given_up_count"] == 1
    assert esc[2]["recovery_notified_at"] and esc[2]["given_up_count"] == 0
    for text in msgs:                                                    # no personal data in chat
        assert not any(p in text for p in personal), text

    # A person fixes the address, then retries the set-aside alert on purpose.
    recreate_mailpit("")
    assert replay().json()["replayed"] == 0                              # the schedule never picks it up
    body = replay(body={"retry_given_up": True}).json()
    assert body["replayed"] == 1 and body["sent"] == 1 and body["escalation"] == "none", body
    assert len(wait_for_mail_count(1)) == 1 and len(mails_to(REJECTED_INBOX)) == 1
    row = db_rows("SELECT alert_status, alert_attempts FROM enquiries WHERE id = %s", (stuck["id"],))[0]
    assert row == {"alert_status": "sent", "alert_attempts": MAX_ALERT_ATTEMPTS + 1}, row
    assert len(chat_messages()) == 5
