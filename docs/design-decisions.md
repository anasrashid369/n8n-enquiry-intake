# Design decisions, in plain English

Each choice below solves a problem small businesses actually have with enquiry forms. The "trade-off" line is what it costs or doesn't cover.

### 1. The database decides what counts as a duplicate, not the workflow
**What:** de-duplication happens inside one Postgres function (`upsert_enquiry`) that locks on the enquiry's identity for the instant it runs.
**Why:** people double-click "Send", browsers retry, and forms get submitted twice. If the workflow checked "does this exist?" and then inserted, two submissions arriving at the same moment would both see "no" and create two records and two alerts. The lock makes the second one wait, see the first, and become a duplicate. Test 10 fires five identical submissions at once and checks there is one record and one email.

### 2. A duplicate is an *exact resubmission*, not "the same person"
**What:** a duplicate means the same email (ignoring case and spaces) **and** the same service **and** the same message (ignoring case and spacing) within 24 hours. Anything else is a new enquiry with its own alert.
**Why:** the first version merged *any* second enquiry from the same email within 24 hours, so a returning customer asking about something new was silently swallowed: not stored, no alert. That is the worst kind of bug for an enquiry system, so the rule is now deliberately narrow. Phone formatting is ignored because people type numbers a dozen different ways. Tests 6 and 11 cover both sides.
**Trade-off:** a near-identical resend ("Hi, any update?") becomes a second enquiry and a second alert. That's the right way round: a human writing again is something the team should see. A client who wants "one thread per person" would get a linked-contact view, which is a next step.

### 3. The lead is saved before anyone is alerted
**What:** order of operations: validate → store → alert → record the alert outcome.
**Why:** the lead is the valuable thing. If the alert fails (email server down, wrong password, quota), the enquiry is already safe in the database.
**Trade-off:** if the database itself is down, the intake can't save anything and answers with an error. The form treats that like n8n being down: it keeps the enquiry in the browser and resends it (decision 12). There is still no server-side fallback for that case (see "Not covered" in the README).

### 4. Failed alerts are recorded, then retried automatically
**What:** the email step is set to *continue on error*. A failure marks the enquiry `failed`, stores the error text, and adds a row to `alert_failures`. The visitor still gets a success-style response (HTTP 202, "saved, alert queued"). A third workflow calls the protected replay **every 5 minutes**, so recovery doesn't depend on someone remembering.
**Why:** most broken automations fail silently: the run turns red and nobody looks. Here every failure is in a table you can query, and it is retried without anyone acting.
**Checked:** with email switched off, an enquiry was submitted and email was switched back on. With **no manual replay**, the alert was delivered by the auto-retry. (This is a manual check, not part of the automated suite.)
**Trade-off:** if email stays broken, retries alone would keep failing quietly. Decision 13 adds the second channel that tells a person.

### 5. Replay is safe to run twice, or at the same time as the auto-retry
**What:** replay first *claims* failed alerts by switching them to `sending` in one database statement, then sends them, then marks each one `sent` or `failed`.
**Why:** if a person and the 5-minute schedule replay at the same moment, the database hands each enquiry to only one of them. Already-sent alerts are never picked up. Test 9 runs replay twice and checks the second run does nothing.
**Trade-off:** if n8n crashed in the middle of sending, an enquiry would sit in `sending`. Replay picks those up again after 10 minutes, so there's a small chance of a second alert after a hard crash. That's the honest cost of "at least once"; the alternative, "at most once", can lose alerts.

### 6. Validation gives field-level errors, and unknown services never lose a lead
**What:** required fields, email format, phone characters and length limits are checked, and errors come back per field (HTTP 422). An unknown or missing "service" value is routed to the general inbox instead of being rejected.
**Why:** a lead is worth more than a tidy dropdown. Rejecting someone because the website's dropdown and the automation's list drifted apart is a classic silent revenue leak.
**Trade-off:** the general inbox needs an owner.

### 7. User text is escaped in the alert email
**What:** names and messages are HTML-escaped before they go into the alert. Newlines are stripped from the subject line.
**Why:** forms attract spam and the occasional attack. Without escaping, `<script>` or a fake "Click here to reset your password" link would render inside your team's inbox. Test 7 checks this.
**Trade-off:** none for the client; the raw message is still stored as written.

### 8. Routing rules live in one small table in the code
**What:** a short map: `website/development/ecommerce → web team`, `seo/marketing → SEO team`, `support/maintenance → support`, everything else → general.
**Why:** it's easy to read, easy to change, and easy to test. For a client, the same map would point at real inboxes, Slack channels or CRM owners.

### 9. The replay endpoint is protected; the intake endpoint is public
**What:** replay requires a secret header (`X-Replay-Token`). Intake has no secret.
**Why:** intake is called by a public website form, so any secret in the page would be visible to everyone; protection there comes from validation, size limits and (in production) rate limiting or a CAPTCHA. Replay changes state and sends email, so it must not be open.
**Trade-off:** no rate limiting in this demo.

### 10. Everything runs locally in Docker, with fake email
**What:** n8n Community Edition, Postgres and Mailpit (a local inbox that catches all email) start with one command. Dummy data only.
**Why:** anyone can run and verify it for free, nothing is sent to real people, and nothing needs a cloud account. For a client, the same workflows run in *their* n8n (cloud or self-hosted) with their real email and CRM, in their own accounts.

### 11. Tests talk to the system like a website would
**What:** 18 pytest cases POST to the real webhook (or use the real form in a headless browser) and then check the real database, the real inbox and the stand-in team chat. Tests 9, 12, 13, 14 and 16 really break something: they stop the mail server, n8n itself, or the chat receiver, and always start them again afterwards, even if the test fails.
**Why:** this tests behaviour the client cares about ("one alert, never lost"), not internal details. The same tests can be re-run after any change, which is what makes handover safe.

### 12. If n8n can't be reached, the form keeps the enquiry in the browser and resends it
**What:** the form saves every enquiry in the visitor's browser (`localStorage`) *before* sending it, and deletes it only when the intake answers (saved, merged or rejected). If n8n can't be reached, gives no answer within 30 seconds, or answers with any error other than a validation error (422), the visitor sees: *"We couldn't reach our enquiry system just now. Your enquiry is saved in this browser and will be sent automatically…"* plus an **email link** with the enquiry already filled in. The page resends after 5, 10, 20 and then every 30 seconds while it is open, and again whenever the visitor opens the page later. Late arrivals are marked `source = "website (sent late from browser)"` so the team can see the lead was delayed.
**Why this and not something bigger:** it is free, needs no extra server, and works with any website. Resending is safe because of decisions 1 and 2: the same enquiry arriving twice is merged into one record with one alert. Test 12 checks the awkward case too: n8n saves the enquiry but the answer never reaches the browser, so the browser sends it again; the result is one record and one alert. (In one run, a request the browser had given up on after 30 seconds, while n8n was still warming up, was processed anyway, so the same enquiry arrived three times; it was still one record, with duplicate counter 2, and one alert.) A server-side relay in front of n8n was considered and rejected for the demo: it is one more thing that can be down, and on a real site the form and n8n are usually on different servers anyway.
**Trade-off, stated plainly:** this only helps if **that browser comes back**: the page stays open, or the visitor opens the site again later on the same device and browser. If they close the tab and never return, or use private browsing, the enquiry is lost; that is why the email link is shown at the same moment. Test 12 includes a visitor who never comes back and confirms their enquiry is *not* saved. Other limits: the copy sits in the visitor's browser until it is delivered (a shared computer would keep it there); an enquiry resent more than 24 hours after a lost answer would no longer be recognised as a duplicate (decision 2); two tabs open at once both resend, which the database merge absorbs. If the browser blocks or fills up storage, the form keeps the outbox in memory instead, so the enquiry is still sent, and resent only while that page stays open; the message then asks the visitor to keep the page open (test 16).

### 13. A second channel tells a person when alerts keep failing, once per incident
**What:** after every replay (the 5-minute schedule or a manual one), n8n asks the database `check_escalation(15)`. If any alert has been unsent for longer than `ESCALATE_AFTER_MINUTES` (default 15), the database opens an **incident** (a row in `escalations`) and n8n posts one message to a Slack-style incoming webhook (`ESCALATION_WEBHOOK_URL`, a JSON body `{"text": "…"}`). When nothing is waiting any more, the incident closes and one "alerts are being delivered again" message goes out. In the demo the webhook is a tiny local receiver (`team-chat/receiver.py`, page at http://localhost:8026) standing in for Slack or Teams.
**Why:** retries fix short outages by themselves; a long one needs a human (a password expired, a mail quota ran out). One message per incident, not one every 5 minutes, because a channel that spams gets muted. The decision of "is there an open incident, and has anyone been told?" lives in the database, like decisions 1 and 5, so overlapping replays can't both send it. Test 13 runs three replays at once, three times, and checks there is still exactly one message. (An earlier version of this check counted an alert that another replay was mid-sending as "recovered", closed the incident and opened a new one; test 13 caught it and the rule was fixed.)
**Privacy:** the chat message says *how many* leads are waiting and the last email error, not names or emails. A chat channel is usually seen by more people than the team inbox.
**If the chat channel is down too:** the failed post is recorded (`notify_error`) and retried at the next check; test 14 covers this. If the incident is over before anyone could be told, nothing is sent afterwards.
**Trade-off:** the check runs only when a replay runs, so a person hears about it between 15 and about 20 minutes after the first failure. It is not tested against real Slack or Teams: the message format is the one Slack's incoming webhooks document; current Microsoft Teams webhooks (made through Workflows) may expect a different body, which would be a small change in the "Compose chat message" node. A real webhook URL is a secret and should be kept out of the repository (in `.env`).

### 14. Escalation settings are checked at start-up
**What:** `ESCALATE_AFTER_MINUTES` must be a whole number and `ESCALATION_WEBHOOK_URL` must start with `http://` or `https://` and contain no quotes, backslashes or spaces; otherwise n8n refuses to start and says why. They are written into the workflows when they are imported, like the credentials, and changing them triggers a re-import.
**Why:** a typo here would otherwise mean a second channel that silently never fires, which is exactly the problem it exists to solve. Test 15 tries three bad values.

### Things deliberately left out (to keep the scope small)
CRM integration · rate limiting / CAPTCHA / honeypot · a server-side fallback when n8n or the database is down (the browser outbox only helps visitors who come back) · monitoring of n8n itself from outside (if n8n is down, it can't escalate either) · AI classification · dashboards · multi-language validation messages. Each is a natural next step for a client project.
