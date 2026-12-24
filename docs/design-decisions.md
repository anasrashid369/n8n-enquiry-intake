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
**Trade-off:** if the database itself is down, the form gets an error and nothing is saved. The form shows "could not reach the service", so the visitor knows. This demo doesn't include an off-site fallback for that case (see "Not covered" in the README).

### 4. Failed alerts are recorded, then retried automatically
**What:** the email step is set to *continue on error*. A failure marks the enquiry `failed`, stores the error text, and adds a row to `alert_failures`. The visitor still gets a success-style response (HTTP 202, "saved, alert queued"). A third workflow calls the protected replay **every 5 minutes**, so recovery doesn't depend on someone remembering.
**Why:** most broken automations fail silently: the run turns red and nobody looks. Here every failure is in a table you can query, and it is retried without anyone acting.
**Checked:** with email switched off, an enquiry was submitted and email was switched back on. With **no manual replay**, the alert was delivered by the auto-retry. (This is a manual check, not part of the automated suite.)
**Trade-off, and what's still missing:** if email stays broken, the retries keep failing and **no person is told**. The smallest fix in a client build is a *second channel*: when any alert has been failing for 15 minutes, send one message to Slack, Teams or SMS (the team's choice, so not built into this demo). It's about an hour's work once the client's channel is known.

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
**What:** 11 pytest cases POST to the real webhook and then check the real database and the real inbox. Test 9 even stops the mail server mid-test.
**Why:** this tests behaviour the client cares about ("one alert, never lost"), not internal details. The same tests can be re-run after any change, which is what makes handover safe.

### Things deliberately left out (to keep the scope small)
CRM integration · a second notification channel when alerts keep failing · rate limiting / CAPTCHA / honeypot · off-site fallback when the database is down · AI classification · dashboards · multi-language validation messages. Each is a natural next step for a client project.
