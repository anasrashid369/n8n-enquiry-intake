"""Eleven scripted end-to-end cases. Each one maps to a promise made to a client."""
import concurrent.futures

from conftest import (compose, db_rows, enquiry, mail_detail, mails, post_enquiry,
                      replay, wait_for_mail_count, wait_for_mailpit)


# 1 ─ The happy path: stored, routed, one alert to the right team.
def test_01_valid_enquiry_is_stored_routed_and_alerted():
    r = post_enquiry(enquiry())
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "created" and body["route"] == "web" and body["alert"] == "sent"

    rows = db_rows("SELECT * FROM enquiries")
    assert len(rows) == 1
    assert rows[0]["alert_status"] == "sent" and rows[0]["alert_attempts"] == 1

    inbox = wait_for_mail_count(1)
    assert len(inbox) == 1
    assert inbox[0]["To"][0]["Address"] == "web-team@studio.example"


# 2 ─ Missing required fields: clear errors, nothing stored, nobody alerted.
def test_02_missing_fields_are_rejected_and_nothing_is_stored():
    r = post_enquiry({"phone": "0123456789"})
    assert r.status_code == 422, r.text
    fields = {e["field"] for e in r.json()["errors"]}
    assert fields == {"name", "email", "message"}
    assert db_rows("SELECT id FROM enquiries") == []
    assert mails() == []


# 3 ─ A malformed email address is rejected with a field-level error.
def test_03_invalid_email_is_rejected():
    r = post_enquiry(enquiry(email="sarah-at-example"))
    assert r.status_code == 422
    assert {"field": "email", "error": "invalid"} in r.json()["errors"]
    assert db_rows("SELECT id FROM enquiries") == []


# 4 ─ Oversized messages are refused rather than silently truncated.
def test_04_oversized_message_is_rejected():
    r = post_enquiry(enquiry(message="x" * 5001))
    assert r.status_code == 422
    assert r.json()["errors"][0]["field"] == "message"
    assert db_rows("SELECT id FROM enquiries") == []


# 5 ─ An unknown dropdown value never loses a lead: it goes to the general inbox.
def test_05_unknown_service_is_routed_to_general_not_lost():
    r = post_enquiry(enquiry(service="Something we don't list"))
    assert r.status_code == 201, r.text
    assert r.json()["route"] == "general"
    inbox = wait_for_mail_count(1)
    assert inbox[0]["To"][0]["Address"] == "hello@studio.example"


# 6 ─ The same enquiry submitted again within 24 h (email in different case and
#     spacing, phone reformatted, message re-spaced): one record, a duplicate
#     counter, and no second alert.
def test_06_exact_resubmission_is_merged_without_a_second_alert():
    assert post_enquiry(enquiry()).status_code == 201
    r = post_enquiry(enquiry(email="  SARAH@Example.com ", phone="02079460000", service="website",
                             message="We need a new website  for our clinic,\nlaunching in March."))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "duplicate" and r.json()["alert"] == "already_sent"

    rows = db_rows("SELECT * FROM enquiries")
    assert len(rows) == 1 and rows[0]["duplicate_count"] == 1
    assert len(wait_for_mail_count(1)) == 1


# 7 ─ HTML / script in a message is stored as-is but escaped in the alert email.
def test_07_html_in_message_is_escaped_in_the_alert():
    payload = '<script>alert("x")</script><b>hi</b>'
    r = post_enquiry(enquiry(message=payload))
    assert r.status_code == 201, r.text
    assert db_rows("SELECT message FROM enquiries")[0]["message"] == payload

    detail = mail_detail(wait_for_mail_count(1)[0]["ID"])
    assert "<script>" not in detail["HTML"]
    assert "&lt;script&gt;" in detail["HTML"]


# 8 ─ Non-English names survive end to end.
def test_08_unicode_name_round_trips():
    r = post_enquiry(enquiry(name="Zoë Ågren-Müller 李", email="zoe@example.com"))
    assert r.status_code == 201, r.text
    assert db_rows("SELECT name FROM enquiries")[0]["name"] == "Zoë Ågren-Müller 李"
    assert "Zoë" in wait_for_mail_count(1)[0]["Subject"]


# 9 ─ The alert service is down: the lead is still kept, the failure is logged,
#     and a protected replay sends the alert exactly once, even if run twice.
#     (The 5-minute auto-retry workflow may fire during this test, so the checks
#     are on the end state: exactly one alert, status sent, replay idempotent.)
def test_09_alert_outage_is_recorded_and_safely_replayed():
    compose("stop", "mailpit")
    try:
        r = post_enquiry(enquiry(email="outage@example.com"))
        assert r.status_code == 202, r.text
        assert r.json()["alert"] == "failed_queued_for_replay"
        row = db_rows("SELECT * FROM enquiries")[0]
        assert row["alert_status"] == "failed" and row["last_error"]
        assert len(db_rows("SELECT id FROM alert_failures")) >= 1
    finally:
        compose("start", "mailpit")
        wait_for_mailpit()

    assert replay(token=None).status_code in (401, 403)       # no token, no replay
    assert replay(token="wrong-token").status_code in (401, 403)

    first = replay()
    assert first.status_code == 200, first.text
    assert first.json()["failed"] == 0
    assert len(wait_for_mail_count(1)) == 1
    assert db_rows("SELECT alert_status FROM enquiries")[0]["alert_status"] == "sent"

    second = replay()
    assert second.json()["replayed"] == 0                      # idempotent
    assert len(mails()) == 1


# 10 ─ Five identical submissions at the same moment (double-clicks, retries):
#      one record, one alert.
def test_10_concurrent_identical_submissions_create_one_record():
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: post_enquiry(enquiry(email="burst@example.com")), range(5)))
    codes = sorted(r.status_code for r in results)
    assert codes.count(201) == 1 and codes.count(200) == 4, codes

    rows = db_rows("SELECT * FROM enquiries")
    assert len(rows) == 1 and rows[0]["duplicate_count"] == 4
    assert len(wait_for_mail_count(1, timeout=5)) == 1


# 11 ─ The same person sends a NEW enquiry within 24 h (different service and
#      message): it must be saved and alerted, not swallowed by the duplicate merge.
def test_11_same_person_new_enquiry_is_saved_and_alerted():
    assert post_enquiry(enquiry()).status_code == 201
    r = post_enquiry(enquiry(service="SEO", message="Separate question: can you also help with our SEO?"))
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "created" and r.json()["route"] == "seo"

    rows = db_rows("SELECT route, message FROM enquiries ORDER BY id")
    assert [x["route"] for x in rows] == ["web", "seo"]
    assert "SEO" in rows[1]["message"]
    inbox = wait_for_mail_count(2)
    assert sorted(m["To"][0]["Address"] for m in inbox) == ["seo-team@studio.example", "web-team@studio.example"]
