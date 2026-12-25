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
                     CHECK (alert_status IN ('pending', 'sending', 'sent', 'failed')),
    alert_attempts   INT         NOT NULL DEFAULT 0,
    alert_sent_at    TIMESTAMPTZ,
    last_error       TEXT,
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

-- 2) Record the outcome of an alert attempt.
CREATE OR REPLACE FUNCTION mark_alert(p_id BIGINT, p_ok BOOLEAN, p_error TEXT)
RETURNS TABLE (r_id BIGINT, r_alert_status TEXT)
LANGUAGE plpgsql AS $$
BEGIN
    IF p_ok THEN
        UPDATE enquiries
           SET alert_status = 'sent', alert_sent_at = now(), last_error = NULL, updated_at = now()
         WHERE id = p_id;
    ELSE
        UPDATE enquiries
           SET alert_status = 'failed', last_error = left(COALESCE(p_error, 'unknown error'), 500),
               updated_at = now()
         WHERE id = p_id;
        INSERT INTO alert_failures (enquiry_id, error)
        VALUES (p_id, left(COALESCE(p_error, 'unknown error'), 500));
    END IF;
    RETURN QUERY SELECT e.id, e.alert_status FROM enquiries e WHERE e.id = p_id;
END;
$$;

-- 3) Claim every alert that needs retrying. Rows move to 'sending' inside this
--    statement, so two replays running at once never pick the same enquiry.
CREATE OR REPLACE FUNCTION claim_alerts_for_replay()
RETURNS SETOF enquiries
LANGUAGE sql AS $$
    UPDATE enquiries
       SET alert_status   = 'sending',
           alert_attempts = alert_attempts + 1,
           updated_at     = now()
     WHERE id IN (
           SELECT id FROM enquiries
            WHERE alert_status IN ('pending', 'failed')
               OR (alert_status = 'sending' AND updated_at < now() - interval '10 minutes')
            ORDER BY id
            FOR UPDATE SKIP LOCKED)
    RETURNING *;
$$;

-- Second channel: when alerts keep failing, tell a person once per incident.
-- An "incident" opens when at least one alert has been unsent for longer than
-- the threshold, and closes when no alert is waiting any more. One row per
-- incident; at most one open incident at a time.
CREATE TABLE IF NOT EXISTS escalations (
    id                    BIGSERIAL PRIMARY KEY,
    opened_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    overdue_count         INT         NOT NULL,           -- unsent alerts when it opened
    oldest_enquiry_at     TIMESTAMPTZ NOT NULL,
    first_error           TEXT,                           -- latest email error at that moment
    notified_at           TIMESTAMPTZ,                    -- "alerts are failing" delivered
    resolved_at           TIMESTAMPTZ,                    -- nothing waiting any more
    recovery_notified_at  TIMESTAMPTZ,                    -- "alerts are flowing again" delivered
    notify_attempts       INT         NOT NULL DEFAULT 0,
    notify_error          TEXT,                           -- why the last webhook post failed
    claimed_at            TIMESTAMPTZ                     -- a notification is being sent right now
);
CREATE UNIQUE INDEX IF NOT EXISTS escalations_one_open ON escalations ((true)) WHERE resolved_at IS NULL;

-- 4) Open or close the incident, then claim any notification that is due.
--    Called after every replay (manual or the 5-minute schedule). Returns zero
--    rows when nothing needs saying, so it is safe to call as often as you like.
--    Personal data is deliberately left out of the result: the chat message
--    says how many leads are waiting, not who they are.
CREATE OR REPLACE FUNCTION check_escalation(p_after_minutes INT)
RETURNS TABLE (r_id BIGINT, r_kind TEXT, r_overdue INT, r_waiting INT,
               r_oldest TIMESTAMPTZ, r_error TEXT, r_after_minutes INT)
LANGUAGE plpgsql AS $$
DECLARE
    v_count   INT;
    v_oldest  TIMESTAMPTZ;
    v_waiting INT;
    v_open    BIGINT;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('check_escalation'));

    SELECT count(*), min(created_at) INTO v_count, v_oldest
      FROM enquiries
     WHERE alert_status <> 'sent'
       AND created_at < now() - make_interval(mins => p_after_minutes);

    -- Alerts not yet delivered at all. One that is being sent right now counts
    -- as waiting: another replay may be mid-send, and "being sent" is not
    -- "recovered". (Found by test 13: overlapping replays closed the incident early.)
    SELECT count(*) INTO v_waiting
      FROM enquiries
     WHERE alert_status <> 'sent';

    SELECT id INTO v_open FROM escalations WHERE resolved_at IS NULL;

    IF v_open IS NULL AND v_count > 0 THEN
        INSERT INTO escalations (overdue_count, oldest_enquiry_at, first_error)
        VALUES (v_count, v_oldest,
                (SELECT last_error FROM enquiries WHERE last_error IS NOT NULL
                  ORDER BY updated_at DESC LIMIT 1));
    ELSIF v_open IS NOT NULL AND v_waiting = 0 THEN
        UPDATE escalations SET resolved_at = now() WHERE id = v_open;
    END IF;

    -- Claim what is due: the "failing" message for an open incident, or the
    -- "recovered" message for a closed one whose "failing" message went out.
    -- A claim older than 2 minutes is treated as abandoned (n8n crashed).
    RETURN QUERY
    UPDATE escalations e
       SET claimed_at = now(), notify_attempts = e.notify_attempts + 1
     WHERE (e.claimed_at IS NULL OR e.claimed_at < now() - interval '2 minutes')
       AND ((e.resolved_at IS NULL AND e.notified_at IS NULL)
            OR (e.resolved_at IS NOT NULL AND e.notified_at IS NOT NULL AND e.recovery_notified_at IS NULL))
    RETURNING e.id,
              CASE WHEN e.resolved_at IS NULL THEN 'escalate' ELSE 'recovered' END,
              e.overdue_count, v_waiting, e.oldest_enquiry_at, e.first_error, p_after_minutes;
END;
$$;

-- 5) Record whether the chat message was delivered. On failure the claim is
--    released, so the next check (at the latest 5 minutes later) tries again.
CREATE OR REPLACE FUNCTION mark_escalation(p_id BIGINT, p_kind TEXT, p_ok BOOLEAN, p_error TEXT)
RETURNS TABLE (r_id BIGINT, r_kind TEXT, r_delivered BOOLEAN)
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE escalations
       SET notified_at          = CASE WHEN p_ok AND p_kind = 'escalate'  THEN now() ELSE notified_at END,
           recovery_notified_at = CASE WHEN p_ok AND p_kind = 'recovered' THEN now() ELSE recovery_notified_at END,
           notify_error         = CASE WHEN p_ok THEN NULL ELSE left(COALESCE(p_error, 'unknown error'), 500) END,
           claimed_at           = NULL
     WHERE id = p_id;
    RETURN QUERY SELECT p_id, p_kind, p_ok;
END;
$$;
