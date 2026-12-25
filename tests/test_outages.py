"""Five cases that really break part of the system (they stop containers).

12  n8n is down while visitors use the real form in a headless browser.
13  Email stays down: a second channel tells the team once (even with overlapping retries),
    then says it recovered.
14  Email AND the chat channel are down: the escalation waits and is sent once.
15  Configuration guard: bad escalation settings stop n8n from starting (no silent misconfiguration).
16  Browser storage is blocked: the form still sends, and still retries while the page is open.

Every outage is undone in a `finally`, so a failing test still leaves the stack healthy.
"""
import concurrent.futures
import os
import re
import subprocess

import pytest
from playwright.sync_api import expect, sync_playwright

from conftest import (ESCALATE_AFTER_MINUTES, ROOT, chat_messages, compose, db_rows, enquiry,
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
@pytest.mark.parametrize("minutes,url,expected", [
    ("15m", "http://team-chat:8026/hooks/x", "ESCALATE_AFTER_MINUTES must be a whole number"),
    ("15", "team-chat:8026/hooks/x", "must start with http:// or https://"),
    ("15", 'http://x/"bad', "must not contain quotes"),
])
def test_15_bad_escalation_settings_stop_start_up(minutes, url, expected):
    out = subprocess.run(
        ["docker", "compose", "run", "--rm", "--no-deps", "-T",
         "-e", f"ESCALATE_AFTER_MINUTES={minutes}", "-e", f"ESCALATION_WEBHOOK_URL={url}", "n8n"],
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
