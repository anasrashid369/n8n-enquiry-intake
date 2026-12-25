# Enquiry intake that doesn't lose leads (n8n + Postgres, local demo)

A small, tested n8n system for website enquiries. It validates each enquiry, saves it, merges accidental resubmissions, routes it to the right team and alerts them once. When the alert can't be sent, the lead is still saved, the failure is recorded, and an automatic retry every 5 minutes (or a protected manual replay) sends the missed alert **once**. (Strictly, "at least once": a second copy is possible only if n8n crashes in the middle of sending; see [design decision 5](docs/design-decisions.md).) If an enquiry's alert is still unsent after 15 minutes (checked with each 5-minute retry, so 15–20 minutes), **one** message goes to a second channel (a Slack/Teams-style webhook), and one more when alerts flow again. If n8n itself can't be reached, the form keeps the enquiry in the visitor's browser, offers an email link, and resends it when the intake is back.

> **Personal demonstration project, not a client deployment.** Built by Anas Rashid to show how I build and test automations. Everything runs locally with dummy data; no email leaves your machine.

```mermaid
flowchart LR
  F[Website form<br>POST /webhook/enquiry] -. n8n unreachable .-> Q[Browser keeps a copy,<br>resends later,<br>shows email link]
  Q -.-> F
  F --> V{Validate}
  V -- invalid --> R422[422 + field errors<br>nothing stored]
  V -- valid --> DB[(Postgres<br>upsert_enquiry:<br>store, or merge an<br>exact resubmission)]
  DB -- duplicate, alert already sent --> R200[200 duplicate]
  DB -- needs alert --> M[Send alert email<br>to routed team]
  M -- sent --> OK[mark sent → 201]
  M -- failed --> FL[mark failed + log error → 202]
  S[Every 5 min] --> RP
  RP[POST /webhook/replay<br>X-Replay-Token] --> C[(claim failed alerts)] --> M2[resend] --> MK[mark sent / failed]
  MK --> E{any alert unsent<br>over 15 min?}
  E -- new incident --> T[one message to team chat]
  E -- all sent again --> T2[one 'recovered' message]
```

## What it demonstrates
| Problem small teams have | What this does | Proven by test |
|---|---|---|
| Junk or incomplete submissions | Field-level validation with clear errors (HTTP 422) | 2, 3, 4 |
| A lead is lost because of a dropdown value | Unknown services are routed to a general inbox, never rejected | 5 |
| The same enquiry is submitted twice (double-click, refresh); the team gets two alerts | Same email + same service + same message within 24 h → one record plus a duplicate counter; one alert | 6 |
| A returning customer asks something new and it's swallowed as a "duplicate" | A different service or message from the same email is a **new** enquiry with its own alert | 11 |
| Double-clicks and retries arrive at the same instant | A database lock means 5 simultaneous submissions give 1 record and 1 alert | 10 |
| Spam or script in a message renders in the team's inbox | Stored as written, HTML-escaped in the alert | 7 |
| Alerts fail silently (expired password, outage) | Lead saved first; failure recorded with its reason; retried automatically every 5 minutes | 9 (+ manual check of the auto-retry, see below) |
| Retrying risks double alerts | Replay claims failed alerts atomically; running it twice is harmless | 9 |
| The automation server is down, so the website form just errors and the lead walks away | The form keeps the enquiry in the visitor's browser, shows an email link, and resends automatically (while the page is open, or when they come back); resends within 24 hours are merged, not duplicated | 12 (n8n really stopped, real form in a headless browser); 16 (browser storage blocked) |
| Email stays broken and nobody notices for days | When an alert is still unsent after 15 minutes, **one** message to a team chat webhook (Slack/Teams style), then one "recovered" message; no names or emails in the chat | 13 |
| The chat channel is down too | The failed chat post is recorded and retried; it still arrives once | 14 |
| A typo in the escalation settings silently disables it | n8n refuses to start and says which setting is wrong | 15 |

Design choices and their trade-offs are explained in [docs/design-decisions.md](docs/design-decisions.md).

## Requirements
- **Docker Desktop** (or Docker Engine with Compose v2), free for personal use
- **Python 3.10+**, only for the demo helper and the tests (test 12 also needs Playwright's Chromium, a one-off download, see below)
- Free local ports: `5678` (n8n), `8025` (Mailpit inbox), `8026` (team chat stand-in), `55432` (Postgres, tests only)

## Start it (one command)
```bash
docker compose up -d --wait
```
The command returns when everything is ready (the n8n container reports *healthy*). On a restart (not the first start) it can return up to about 30 seconds before the form works; if you send the form in that window, it says it couldn't reach the enquiry system, keeps the enquiry and resends it by itself a few seconds later.

**How long it takes.** The first start downloads about 1.5 GB of images (plus a small Python image for the team chat stand-in), then n8n sets up its own database and imports and publishes the three workflows. Each n8n setup command starts a full copy of n8n, which is slow on a busy or modest machine. On the author's Windows laptop, after the images were downloaded:
- 2 minutes (118 s) on a quiet machine
- 7 minutes (417 s) for an independent tester on the same laptop while another large download was running
- 3 to 5 minutes (189 s and 299 s) for two fresh starts of the current version (with the team chat container), while a large download was running
- about 75 seconds for later starts, when the workflows haven't changed (seeding is skipped)

`--wait` prints nothing until n8n is ready. To watch progress, run `docker compose logs -f n8n` in a second terminal: it shows each `[seed]` step as it happens.

| Open | URL |
|---|---|
| Demo website form | open `form/index.html` in your browser |
| Team inbox (all alert emails land here) | http://localhost:8025 |
| Team chat (local stand-in for Slack/Teams: escalation messages land here) | http://localhost:8026 |
| n8n editor (create a local owner account the first time) | http://localhost:5678 |

Stop: `docker compose down`. Stop **and delete all demo data**: `docker compose down -v`.

## Try it in 2 minutes
```bash
python demo.py reset       # empty database and inbox
python demo.py good        # new enquiry → 201, one alert to the web team
python demo.py duplicate   # same enquiry again (email in capitals, phone reformatted) → 200 duplicate, no new alert
python demo.py followup    # same person, NEW question → 201, saved and alerted (not lost in the merge)
python demo.py bad         # invalid input → 422 with field errors
python demo.py outage      # stops the mail server, submits → 202, lead saved, failure logged
python demo.py status      # see the database: alert_status = failed, error recorded
python demo.py escalate    # demo shortcut: pretends 15 min passed → ONE message at http://localhost:8026
python demo.py replay      # restarts mail; replay without token → 403, with token → sent 1, again → 0
                           # (or just wait: the auto-retry sends it within 5 minutes)
                           # after `escalate`, the team chat also gets one "delivered again" message
```

**n8n down:** `docker compose stop n8n`, send the form: it says the enquiry is kept in the browser and shows an email link. `docker compose start n8n` and leave the page open: about 1–2 minutes later (n8n's restart time) it reports "Your enquiry has now been delivered", and Mailpit shows one alert.

## Run the tests
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r tests/requirements.txt
python -m playwright install chromium     # one-off: the headless browser for test 12
pytest -v
```
If the Chromium download is a problem, `PLAYWRIGHT_CHANNEL=chrome pytest -v` (or `msedge`) uses a Chrome or Edge that is already installed instead.
The tests use the running stack the way a website would: they POST to the webhook (test 12 uses the real form in a headless browser) and then check the real database, the real inbox and the team chat stand-in. Each test starts from an empty database, inbox and chat. Some tests really break things and always repair them afterwards, even if they fail:
- test 9 stops Mailpit; tests 13 and 14 stop Mailpit and (14) the team chat receiver;
- test 12 stops **n8n itself** and waits for it to restart (64–107 s for that test in the runs so far), the slowest test;
- test 15 starts three throwaway n8n containers with bad settings (the running one is not touched);
- test 16 blocks the browser's storage and stops n8n: the form must still send, and keep the enquiry in memory while the page is open.

Tests 13 and 14 don't wait 15 minutes: they move the enquiry's timestamp back in the database. If you change `ESCALATE_AFTER_MINUTES`, set the same variable in the shell that runs `pytest`.

### Latest results (real runs, not illustrative)
| Date | Environment | Result |
|---|---|---|
| 26 Dec 2026 (latest) | Windows 11, Docker Desktop 29.6.1, n8n 3.7.6, Postgres 16, Python 3.11.9, Playwright 1.66.1 | **18 passed in 408.55 s** after `docker compose down -v` and a fresh `up -d --wait` (447 s) with the current files (test 16 added), browser tests using Playwright's Chromium. Test 16 was also run against the previous form and failed as expected (stuck on "Sending…"). Not yet repeated by an independent tester. |
| 26 Dec 2026 (earlier, 17-test version) | Windows 11, Docker Desktop 29.6.1, n8n 3.7.6, Postgres 16, Python 3.11.9, Playwright 1.66.1 | **17 passed in 360.63 s** after `docker compose down -v` and a fresh `up -d --wait` (299 s) with the current files, browser test using Playwright's Chromium. An earlier full run on a fresh stack, with slightly earlier files and Google Chrome for the browser test: 17 passed in 652.72 s. Test 12 alone with the default headless browser: passed in 76 s. Not yet repeated by an independent tester. |
| 24 Dec 2026 | Windows 11, Docker Desktop 29.6.1, n8n 3.7.6, Postgres 16, Python 3.11.9 | **11 passed in each of 2 runs** after a clean rebuild with the files at that time (93–96 s per run). An independent tester following only this README on the same machine: **11 passed in 122.74 s**, plus all four browser-form cases (valid, resubmitted, invalid email, HTML in the message) behaving as described. Earlier 10-test version: 10 passed in each of 4 runs. |

The 24 Dec results are for the earlier 11-test version. The 5-minute auto-retry has no automated test (it would make the suite wait up to 5 minutes). It was checked by hand: email switched off → enquiry submitted → email switched back on → **no manual replay** → the alert arrived on its own 91 s later (one email, 2 attempts recorded). Checked once, on Windows.

## Files
```
docker-compose.yml               n8n + Postgres + Mailpit + team chat stand-in
db/init.sql                      tables + 5 functions (store/dedupe, mark alert, claim for replay,
                                 check escalation, mark escalation)
n8n/seed/workflows/*.json        the three n8n workflows (intake, replay + escalation, 5-minute auto-retry)
n8n/seed/credentials.template.json   local demo credentials (secrets come from env vars)
n8n/seed/entrypoint.sh           imports and publishes the workflows on start
form/index.html                  a plain demo enquiry form (keeps unsent enquiries and resends them)
team-chat/receiver.py            local stand-in for a Slack/Teams incoming webhook (standard library only)
demo.py                          helper for the 2-minute demo (standard library only)
tests/                           18 end-to-end pytest cases (test_intake.py: 1–11, test_outages.py: 12–16)
docs/design-decisions.md         why it's built this way, with trade-offs
```

## Configuration
The defaults are **local demo values**. To change them, copy `.env.example` to `.env` and edit it (Compose reads it automatically):
`POSTGRES_PASSWORD`, `REPLAY_TOKEN`, `N8N_ENCRYPTION_KEY`, `N8N_VERSION` (pinned to 3.7.6), `ESCALATE_AFTER_MINUTES` (default 15) and `ESCALATION_WEBHOOK_URL` (default: the local stand-in). Changing either escalation setting makes n8n re-import the workflows on the next start.

The fallback email address shown by the form is `FALLBACK_EMAIL` at the top of the script in `form/index.html`.

The routing rules (which service goes to which team inbox) are in the **Validate** node of the intake workflow (`ROUTES` and `TEAM_INBOX`).

## Not covered (deliberately, to keep it small)
**If n8n is down and the visitor doesn't come back, the enquiry is lost.** The form keeps an unsent enquiry only in that visitor's browser: it is delivered if the page stays open or they open the site again later on the same device and browser. If they close the tab for good, use private browsing, or switch device, it is gone; the form shows an email link at that moment for this reason, and test 12 includes such a visitor to prove the limit. A client build that can't accept this would add a server-side fallback (for example the website's own server, or a second simple endpoint, storing the raw submission).

**If n8n itself is down, nobody is told** (it can't escalate its own outage); a client build adds outside monitoring that checks n8n's health address. **If the database is down**, the intake answers with an error, the form keeps and resends the enquiry as above, and no escalation can be raised (it lives in the database). **If email and the chat channel both stay down**, everything is recorded and retried, but no person hears about it until one of them works. If an incident ends before the chat message could be delivered, nothing is sent afterwards.

The escalation is tested only against the local stand-in, **not against real Slack or Microsoft Teams** (current Teams webhooks may need a different message body). It reaches a person between 15 and about 20 minutes after the enquiry arrived (by design; not timed), because it is checked when the 5-minute retry runs and is measured from the enquiry's arrival. **An alert that can never be delivered** (for example a wrong team address) keeps the incident open, so a later outage is not announced again, and retries have no upper limit. The automatic 5-minute schedule itself still has no automated test (the tests call the same replay directly).

**Limits of the browser outbox:** queued enquiries never expire and are not encrypted, so any script on the client's site (analytics, chat widgets) can read them, and so can the next person on a shared computer. If the browser blocks storage, the enquiry is kept only in memory and resent only while that page stays open (test 16). A late enquiry is stored with its delivery time; the original `queued_at` time isn't sent. A stale resend that now gets a 422 is deleted from the browser and lost. The form was tested only in Chromium/Chrome, not Safari or Firefox. Team chat timestamps are UTC.

Edge cases found by an independent tester: a request that isn't valid JSON gets n8n's own 422 message rather than the field list; a request body of many megabytes (20 MB tested) gets a plain HTTP 500 (nothing is saved and the system stays up); form-encoded posts are also accepted. The duplicate check ignores letter case and extra spaces in the message. A resent enquiry is recognised as a duplicate only within 24 hours. No real CRM · no rate limiting, CAPTCHA or honeypot · no AI classification. Each is a normal next step in a client project.

## What this would look like for your business
- **Your form stays as it is.** Many form tools can post to a webhook (some need a paid plan or add-on); I check yours before quoting.
- **Alerts go where your team already works:** email, Slack or Teams, and, where it has an API, your CRM.
- **Hosting:** either n8n's own paid cloud plan or self-hosted on a server you control. You own the account and the workflows.
- **Scope and price are fixed and agreed in writing before any work starts.** You get a handover note and the same kind of tests as this repo.
- **The first call is about your current form and where enquiries get lost.** Nothing is built before you agree a scope.

## Before production (what this demo deliberately skips)
- Replace every default secret (`POSTGRES_PASSWORD`, `REPLAY_TOKEN`, `N8N_ENCRYPTION_KEY`).
- Restrict CORS on the intake webhook from `*` to the client's own domain.
- Add a CAPTCHA or honeypot field, and rate limiting.
- Serve n8n over HTTPS and turn secure cookies back on (`N8N_SECURE_COOKIE`).
- Point `ESCALATION_WEBHOOK_URL` at the team's real Slack or Teams webhook (kept in `.env`, it's a secret) and send one test message; check the message format for Teams (see design decision 13).
- Set the form's `INTAKE` address and `FALLBACK_EMAIL` to the client's own; add monitoring of n8n itself from outside (n8n can't report its own outage).

## Troubleshooting
- **Port already in use:** stop whatever uses 5678/8025/8026/55432, or change the left-hand port numbers in `docker-compose.yml`.
- **`entrypoint.sh: not found` or `\r` errors on Windows:** the script must keep LF line endings. `.gitattributes` enforces this; if you copied the files another way, convert `n8n/seed/entrypoint.sh` to LF.
- **Start from scratch:** `docker compose down -v && docker compose up -d --wait`.
- The log line "Failed to start Python task runner" is harmless: this demo uses only JavaScript Code nodes.

## Licences
n8n is used under its [Sustainable Use License](https://docs.n8n.io/sustainable-use-license/) (self-hosted, free for this kind of personal and demo use). Postgres, Mailpit, Python and Playwright are open source. This repository's own files are released under the [MIT License](LICENSE).
