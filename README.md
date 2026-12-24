# Enquiry intake that doesn't lose leads (n8n + Postgres, local demo)

A small, tested n8n system for website enquiries. It validates each enquiry, saves it, merges accidental resubmissions, routes it to the right team and alerts them once. When the alert can't be sent, the lead is still saved, the failure is recorded, and an automatic retry every 5 minutes (or a protected manual replay) sends the missed alert **once**. (Strictly, "at least once": a second copy is possible only if n8n crashes in the middle of sending; see [design decision 5](docs/design-decisions.md).)

> **Personal demonstration project, not a client deployment.** Built by Anas Rashid to show how I build and test automations. Everything runs locally with dummy data; no email leaves your machine.

```mermaid
flowchart LR
  F[Website form<br>POST /webhook/enquiry] --> V{Validate}
  V -- invalid --> R422[422 + field errors<br>nothing stored]
  V -- valid --> DB[(Postgres<br>upsert_enquiry:<br>store, or merge an<br>exact resubmission)]
  DB -- duplicate, alert already sent --> R200[200 duplicate]
  DB -- needs alert --> M[Send alert email<br>to routed team]
  M -- sent --> OK[mark sent → 201]
  M -- failed --> FL[mark failed + log error → 202]
  S[Every 5 min] --> RP
  RP[POST /webhook/replay<br>X-Replay-Token] --> C[(claim failed alerts)] --> M2[resend] --> MK[mark sent / failed]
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

Design choices and their trade-offs are explained in [docs/design-decisions.md](docs/design-decisions.md).

## Requirements
- **Docker Desktop** (or Docker Engine with Compose v2), free for personal use
- **Python 3.10+**, only for the demo helper and the tests
- Free local ports: `5678` (n8n), `8025` (Mailpit inbox), `55432` (Postgres, tests only)

## Start it (one command)
```bash
docker compose up -d --wait
```
The command returns when everything is ready (the n8n container reports *healthy*). On a restart (not the first start) it can return up to about 30 seconds before the form works; if the form says "Could not reach the intake service", wait half a minute and send again.

**How long it takes.** The first start downloads about 1.5 GB of images, then n8n sets up its own database and imports and publishes the three workflows. Each n8n setup command starts a full copy of n8n, which is slow on a busy or modest machine. On the author's Windows laptop, after the images were downloaded:
- 2 minutes (118 s) on a quiet machine
- 7 minutes (417 s) for an independent tester on the same laptop while another large download was running
- about 75 seconds for later starts, when the workflows haven't changed (seeding is skipped)

`--wait` prints nothing until n8n is ready. To watch progress, run `docker compose logs -f n8n` in a second terminal: it shows each `[seed]` step as it happens.

| Open | URL |
|---|---|
| Demo website form | open `form/index.html` in your browser |
| Team inbox (all alert emails land here) | http://localhost:8025 |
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
python demo.py replay      # restarts mail; replay without token → 403, with token → sent 1, again → 0
                           # (or just wait: the auto-retry sends it within 5 minutes)
```

## Run the tests
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -r tests/requirements.txt
pytest -v
```
The tests use the running stack the way a website would: they POST to the webhook and then check the real database and the real inbox. Test 9 stops and restarts the Mailpit container. Each test starts from an empty database and inbox.

### Latest results (real runs, not illustrative)
| Date | Environment | Result |
|---|---|---|
| 24 Dec 2026 | Windows 11, Docker Desktop 29.6.1, n8n 3.7.6, Postgres 16, Python 3.11.9 | **11 passed in each of 2 runs** after a clean rebuild with the current files (93–96 s per run). An independent tester following only this README on the same machine: **11 passed in 122.74 s**, plus all four browser-form cases (valid, resubmitted, invalid email, HTML in the message) behaving as described. Earlier 10-test version: 10 passed in each of 4 runs. |

The 5-minute auto-retry has no automated test (it would make the suite wait up to 5 minutes). It was checked by hand: email switched off → enquiry submitted → email switched back on → **no manual replay** → the alert arrived on its own 91 s later (one email, 2 attempts recorded). Checked once, on Windows.

## Files
```
docker-compose.yml               n8n + Postgres + Mailpit
db/init.sql                      tables + 3 functions (store/dedupe, mark alert, claim for replay)
n8n/seed/workflows/*.json        the three n8n workflows (intake, replay, 5-minute auto-retry)
n8n/seed/credentials.template.json   local demo credentials (secrets come from env vars)
n8n/seed/entrypoint.sh           imports and publishes the workflows on start
form/index.html                  a plain demo enquiry form
demo.py                          helper for the 2-minute demo (standard library only)
tests/                           11 end-to-end pytest cases
docs/design-decisions.md         why it's built this way, with trade-offs
```

## Configuration
The defaults are **local demo values**. To change them, copy `.env.example` to `.env` and edit it (Compose reads it automatically):
`POSTGRES_PASSWORD`, `REPLAY_TOKEN`, `N8N_ENCRYPTION_KEY`, `N8N_VERSION` (pinned to 3.7.6).

The routing rules (which service goes to which team inbox) are in the **Validate** node of the intake workflow (`ROUTES` and `TEAM_INBOX`).

## Not covered (deliberately, to keep it small)
**If n8n itself is down**, the form shows "could not reach the intake service" and the enquiry is **not** saved; a client build would add a fallback (for example, the form also emailing the inbox directly). Edge cases found by an independent tester: a request that isn't valid JSON gets n8n's own 422 message rather than the field list; a request body of many megabytes (20 MB tested) gets a plain HTTP 500 (nothing is saved and the system stays up); form-encoded posts are also accepted. The duplicate check ignores letter case and extra spaces in the message. No real CRM · **no second channel telling a person that alerts keep failing** (retries are automatic, but nobody is notified if email stays down; in a client build this would be a Slack/Teams/SMS message after ~15 minutes of failures) · no rate limiting, CAPTCHA or honeypot · no fallback if the database itself is down (the form shows an error) · no AI classification. Each is a normal next step in a client project.

## What this would look like for your business
- **Your form stays as it is.** Most form tools (WordPress plugins, Webflow, HubSpot, a custom site) can post to a webhook, so the change is pointing the form at your n8n address.
- **Alerts go where your team already works:** email, Slack or Teams, and, where it has an API, your CRM.
- **Hosting:** either n8n's own paid cloud plan or self-hosted on a server you control. You own the account and the workflows.
- **Scope and price are fixed and agreed in writing before any work starts.** You get a handover note and the same kind of tests as this repo.
- **The first call is about your current form and where enquiries get lost.** Nothing is built before you agree a scope.

## Before production (what this demo deliberately skips)
- Replace every default secret (`POSTGRES_PASSWORD`, `REPLAY_TOKEN`, `N8N_ENCRYPTION_KEY`).
- Restrict CORS on the intake webhook from `*` to the client's own domain.
- Add a CAPTCHA or honeypot field, and rate limiting.
- Serve n8n over HTTPS and turn secure cookies back on (`N8N_SECURE_COOKIE`).
- Add the second alert channel and a fallback for when n8n is down (see above).

## Troubleshooting
- **Port already in use:** stop whatever uses 5678/8025/55432, or change the left-hand port numbers in `docker-compose.yml`.
- **`entrypoint.sh: not found` or `\r` errors on Windows:** the script must keep LF line endings. `.gitattributes` enforces this; if you copied the files another way, convert `n8n/seed/entrypoint.sh` to LF.
- **Start from scratch:** `docker compose down -v && docker compose up -d --wait`.
- The log line "Failed to start Python task runner" is harmless: this demo uses only JavaScript Code nodes.

## Licences
n8n is used under its [Sustainable Use License](https://docs.n8n.io/sustainable-use-license/) (self-hosted, free for this kind of personal and demo use). Postgres and Mailpit are open source. This repository's own files are released under the [MIT License](LICENSE).
