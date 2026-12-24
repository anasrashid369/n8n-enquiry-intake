-- Enquiry intake demo: schema and the three functions the n8n workflows call.
-- All business rules that must be race-safe (de-duplication, alert claiming)
-- live here, inside single database transactions, not in workflow memory.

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
