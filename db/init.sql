-- Enquiry intake demo: schema and the five functions the n8n workflows call.
-- All business rules that must be race-safe (de-duplication, alert claiming,
-- escalating once per incident) live here, inside single database
-- transactions, not in workflow memory.

CREATE TABLE IF NOT EXISTS enquiries (
    id               BIGSERIAL PRIMARY KEY,
    dedupe_key       TEXT        NOT NULL,              -- email + hash of service and message
    name             TEXT        NOT NULL,
    email            TEXT        NOT NULL,
    phone            TEXT,
    company          TEXT,
    service          TEXT        NOT NULL,
    route            TEXT        NOT NULL,              -- which team gets the alert
    message          TEXT        NOT NULL,
    source           TEXT        NOT NULL DEFAULT 'website',
    duplicate_count  INT         NOT NULL DEFAULT 0,
    alert_status     TEXT        NOT NULL DEFAULT 'pending'
                     CHECK (alert_status IN ('pending', 'sending', 'sent', 'failed', 'given_up')),
    alert_attempts   INT         NOT NULL DEFAULT 0,
    alert_sent_at    TIMESTAMPTZ,
    last_error       TEXT,
    gave_up_at       TIMESTAMPTZ,                       -- retries stopped (decision 15)
    give_up_notice   BIGINT,                            -- escalations row that reported it
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS enquiries_dedupe_idx ON enquiries (dedupe_key, created_at DESC);
CREATE INDEX IF NOT EXISTS enquiries_alert_idx  ON enquiries (alert_status);

-- Every failed alert attempt is kept, so nothing fails silently.
CREATE TABLE IF NOT EXISTS alert_failures (
    id          BIGSERIAL PRIMARY KEY,
    enquiry_id  BIGINT      NOT NULL REFERENCES enquiries (id),
    error       TEXT        NOT NULL,
    failed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 1) Store an enquiry, or recognise an exact resubmission, and atomically
--    decide whether this call should send the alert.
--    A duplicate = same email AND same service AND same message (ignoring case
--    and spacing) within 24 hours: double-clicks, refreshes, retries.
--    The same person asking something NEW is a new enquiry with its own alert,
--    so a returning customer is never swallowed by the merge.
--    The advisory lock serialises concurrent identical submissions,
--    so five identical clicks produce one row and one alert.
CREATE OR REPLACE FUNCTION upsert_enquiry(
    p_key TEXT, p_name TEXT, p_email TEXT, p_phone TEXT, p_company TEXT,
    p_service TEXT, p_route TEXT, p_message TEXT, p_source TEXT)
RETURNS TABLE (r_id BIGINT, r_action TEXT, r_route TEXT, r_should_alert BOOLEAN)
LANGUAGE plpgsql AS $$
DECLARE
    v_key    TEXT := p_key || '|' || md5(lower(btrim(p_service)) || '|' ||
                                         lower(regexp_replace(btrim(p_message), '\s+', ' ', 'g')));
    v_id     BIGINT;
    v_action TEXT;
    v_claim  BOOLEAN;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext(v_key));

    SELECT e.id INTO v_id
      FROM enquiries e
     WHERE e.dedupe_key = v_key
       AND e.created_at > now() - interval '24 hours'
     ORDER BY e.created_at DESC
     LIMIT 1;

    IF v_id IS NOT NULL THEN
        UPDATE enquiries
           SET duplicate_count = duplicate_count + 1,
               last_seen_at    = now(),
               updated_at      = now()
         WHERE id = v_id;
        v_action := 'duplicate';
    ELSE
        INSERT INTO enquiries (dedupe_key, name, email, phone, company,
                               service, route, message, source)
        VALUES (v_key, p_name, p_email, NULLIF(p_phone, ''), NULLIF(p_company, ''),
                p_service, p_route, p_message, COALESCE(NULLIF(p_source, ''), 'website'))
        RETURNING id INTO v_id;
        v_action := 'created';
    END IF;

    -- Claim the alert only if it has not been sent (covers a duplicate whose
    -- original alert failed) and nobody else is sending it right now.
    UPDATE enquiries
       SET alert_status   = 'sending',
           alert_attempts = alert_attempts + 1,
           updated_at     = now()
     WHERE id = v_id
       AND (alert_status IN ('pending', 'failed')
            OR (alert_status = 'sending' AND updated_at < now() - interval '10 minutes'));
    v_claim := FOUND;

    RETURN QUERY SELECT e.id, v_action, e.route, v_claim FROM enquiries e WHERE e.id = v_id;
END;
$$;

-- 2) Record the outcome of an alert attempt. The replay passes its attempt
--    limit: a failure at or past it stops the retries for that alert
--    ('given_up', decision 15). The lead stays saved; the team chat is told once.
--    The intake passes no limit (its first attempt never gives up).
CREATE OR REPLACE FUNCTION mark_alert(p_id BIGINT, p_ok BOOLEAN, p_error TEXT,
                                      p_max_attempts INT DEFAULT NULL)
RETURNS TABLE (r_id BIGINT, r_alert_status TEXT)
LANGUAGE plpgsql AS $$
BEGIN
    IF p_ok THEN
        UPDATE enquiries
           SET alert_status = 'sent', alert_sent_at = now(), last_error = NULL,
               gave_up_at = NULL, updated_at = now()
         WHERE id = p_id;
    ELSE
        UPDATE enquiries
           SET alert_status   = CASE WHEN alert_attempts >= p_max_attempts THEN 'given_up' ELSE 'failed' END,
               gave_up_at     = CASE WHEN alert_attempts >= p_max_attempts THEN now() ELSE NULL END,
               give_up_notice = NULL,
               last_error     = left(COALESCE(p_error, 'unknown error'), 500),
               updated_at     = now()
         WHERE id = p_id;
        INSERT INTO alert_failures (enquiry_id, error)
        VALUES (p_id, left(COALESCE(p_error, 'unknown error'), 500));
    END IF;
    RETURN QUERY SELECT e.id, e.alert_status FROM enquiries e WHERE e.id = p_id;
END;
$$;

-- 3) Claim every alert that needs retrying. Rows move to 'sending' inside this
--    statement, so two replays running at once never pick the same enquiry.
--    First, any alert that has already used up its attempts by another path
--    (a resubmission retried it, or n8n crashed mid-send) is given up instead
--    of claimed, so no alert is ever tried more than p_max_attempts times by
--    the schedule. p_retry_given_up = true (the manual replay, sent on purpose
--    by a person after fixing the cause) claims given-up alerts once more.
CREATE OR REPLACE FUNCTION claim_alerts_for_replay(p_max_attempts INT, p_retry_given_up BOOLEAN DEFAULT false)
RETURNS SETOF enquiries
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE enquiries
       SET alert_status = 'given_up', gave_up_at = now(), give_up_notice = NULL, updated_at = now()
     WHERE id IN (
           SELECT id FROM enquiries
            WHERE alert_attempts >= p_max_attempts
              AND (alert_status IN ('pending', 'failed')
                   OR (alert_status = 'sending' AND updated_at < now() - interval '10 minutes'))
            FOR UPDATE SKIP LOCKED);

    RETURN QUERY
    UPDATE enquiries
       SET alert_status   = 'sending',
           alert_attempts = alert_attempts + 1,
           updated_at     = now()
     WHERE id IN (
           SELECT id FROM enquiries
            WHERE alert_status IN ('pending', 'failed')
               OR (alert_status = 'sending' AND updated_at < now() - interval '10 minutes')
               OR (p_retry_given_up AND alert_status = 'given_up')
            ORDER BY id
            FOR UPDATE SKIP LOCKED)
    RETURNING *;
END;
$$;

-- Second channel: when alerts keep failing, tell a person once per incident.
-- An "incident" (kind 'outage') opens when at least one alert has been unsent
-- for longer than the threshold, and closes when no alert is waiting for a
-- retry any more (sent, or given up). One row per incident; at most one open
-- incident at a time. A 'given_up' row is a one-off notice: "N alerts could not
-- be delivered after their last attempt, a person must look" (decision 15).
CREATE TABLE IF NOT EXISTS escalations (
    id                    BIGSERIAL PRIMARY KEY,
    kind                  TEXT        NOT NULL DEFAULT 'outage' CHECK (kind IN ('outage', 'given_up')),
    opened_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    overdue_count         INT         NOT NULL,           -- unsent (or given-up) alerts when it opened
    oldest_enquiry_at     TIMESTAMPTZ NOT NULL,
    first_error           TEXT,                           -- latest email error at that moment
    notified_at           TIMESTAMPTZ,                    -- "alerts are failing" delivered
    resolved_at           TIMESTAMPTZ,                    -- nothing waiting any more
    recovery_notified_at  TIMESTAMPTZ,                    -- "alerts are flowing again" delivered
    notify_attempts       INT         NOT NULL DEFAULT 0,
    notify_error          TEXT,                           -- why the last webhook post failed
    claimed_at            TIMESTAMPTZ,                    -- a notification is being sent right now
    attempts_used         INT,                            -- given_up: fewest attempts among those alerts
    given_up_count        INT         NOT NULL DEFAULT 0  -- outage: alerts given up while it was open
);
CREATE UNIQUE INDEX IF NOT EXISTS escalations_one_open ON escalations ((true))
    WHERE resolved_at IS NULL AND kind = 'outage';

-- 4) Open or close the incident, report newly given-up alerts, then claim any
--    notification that is due. Called after every replay (manual or the
--    5-minute schedule). Returns zero rows when nothing needs saying, so it is
--    safe to call as often as you like.
--    Personal data is deliberately left out of the result: the chat message
--    says how many leads are waiting, not who they are.
CREATE OR REPLACE FUNCTION check_escalation(p_after_minutes INT)
RETURNS TABLE (r_id BIGINT, r_kind TEXT, r_overdue INT, r_waiting INT,
               r_oldest TIMESTAMPTZ, r_error TEXT, r_after_minutes INT,
               r_attempts INT, r_given_up INT)
LANGUAGE plpgsql AS $$
DECLARE
    v_count   INT;
    v_oldest  TIMESTAMPTZ;
    v_waiting INT;
    v_open    BIGINT;
    v_opened  TIMESTAMPTZ;
    v_notice  BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('check_escalation'));

    -- Given-up alerts are not "waiting": nothing will retry them by itself,
    -- so they are reported once on their own (below) instead of holding an
    -- incident open for ever. (decision 15)
    SELECT count(*), min(created_at) INTO v_count, v_oldest
      FROM enquiries
     WHERE alert_status NOT IN ('sent', 'given_up')
       AND created_at < now() - make_interval(mins => p_after_minutes);

    -- Alerts not yet delivered at all. One that is being sent right now counts
    -- as waiting: another replay may be mid-send, and "being sent" is not
    -- "recovered". (Found by test 13: overlapping replays closed the incident early.)
    SELECT count(*) INTO v_waiting
      FROM enquiries
     WHERE alert_status NOT IN ('sent', 'given_up');

    -- One notice for every batch of newly given-up alerts.
    IF EXISTS (SELECT 1 FROM enquiries WHERE alert_status = 'given_up' AND give_up_notice IS NULL) THEN
        INSERT INTO escalations (kind, overdue_count, oldest_enquiry_at, first_error,
                                 resolved_at, attempts_used)
        SELECT 'given_up', count(*), min(created_at),
               (array_agg(last_error ORDER BY updated_at DESC))[1], now(), min(alert_attempts)
          FROM enquiries
         WHERE alert_status = 'given_up' AND give_up_notice IS NULL
        RETURNING id INTO v_notice;
        UPDATE enquiries SET give_up_notice = v_notice
         WHERE alert_status = 'given_up' AND give_up_notice IS NULL;
    END IF;

    SELECT id, opened_at INTO v_open, v_opened
      FROM escalations WHERE resolved_at IS NULL AND kind = 'outage';

    IF v_open IS NULL AND v_count > 0 THEN
        INSERT INTO escalations (overdue_count, oldest_enquiry_at, first_error)
        VALUES (v_count, v_oldest,
                (SELECT last_error FROM enquiries
                  WHERE last_error IS NOT NULL AND alert_status <> 'given_up'
                  ORDER BY updated_at DESC LIMIT 1));
    ELSIF v_open IS NOT NULL AND v_waiting = 0 THEN
        UPDATE escalations
           SET resolved_at    = now(),
               given_up_count = (SELECT count(*) FROM enquiries
                                  WHERE alert_status = 'given_up' AND gave_up_at >= v_opened)
         WHERE id = v_open;
    END IF;

    -- Claim what is due: a given-up notice; the "failing" message for an open
    -- incident; or the "recovered" message for a closed one whose "failing"
    -- message went out. A claim older than 2 minutes is treated as abandoned
    -- (n8n crashed). Given-up notices come first, so the chat reads in order.
    RETURN QUERY
    WITH claimed AS (
        UPDATE escalations e
           SET claimed_at = now(), notify_attempts = e.notify_attempts + 1
         WHERE (e.claimed_at IS NULL OR e.claimed_at < now() - interval '2 minutes')
           AND ((e.kind = 'given_up' AND e.notified_at IS NULL)
                OR (e.kind = 'outage' AND e.resolved_at IS NULL AND e.notified_at IS NULL)
                OR (e.kind = 'outage' AND e.resolved_at IS NOT NULL AND e.notified_at IS NOT NULL
                    AND e.recovery_notified_at IS NULL))
        RETURNING e.*)
    SELECT c.id,
           CASE WHEN c.kind = 'given_up' THEN 'given_up'
                WHEN c.resolved_at IS NULL THEN 'escalate' ELSE 'recovered' END,
           c.overdue_count, v_waiting, c.oldest_enquiry_at, c.first_error, p_after_minutes,
           c.attempts_used, c.given_up_count
      FROM claimed c
     ORDER BY (c.kind = 'given_up') DESC, c.id;
END;
$$;

-- 5) Record whether the chat message was delivered. On failure the claim is
--    released, so the next check (at the latest 5 minutes later) tries again.
CREATE OR REPLACE FUNCTION mark_escalation(p_id BIGINT, p_kind TEXT, p_ok BOOLEAN, p_error TEXT)
RETURNS TABLE (r_id BIGINT, r_kind TEXT, r_delivered BOOLEAN)
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE escalations
       SET notified_at          = CASE WHEN p_ok AND p_kind IN ('escalate', 'given_up') THEN now() ELSE notified_at END,
           recovery_notified_at = CASE WHEN p_ok AND p_kind = 'recovered' THEN now() ELSE recovery_notified_at END,
           notify_error         = CASE WHEN p_ok THEN NULL ELSE left(COALESCE(p_error, 'unknown error'), 500) END,
           claimed_at           = NULL
     WHERE id = p_id;
    RETURN QUERY SELECT p_id, p_kind, p_ok;
END;
$$;
