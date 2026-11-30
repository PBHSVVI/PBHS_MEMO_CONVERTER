-- Proposed deployment only. This file is deliberately outside supabase/migrations.
BEGIN;

CREATE ROLE memo_phase107_worker NOLOGIN;
CREATE SCHEMA memo_credit;
REVOKE ALL ON SCHEMA memo_credit FROM PUBLIC;
GRANT USAGE ON SCHEMA memo_credit TO memo_phase107_worker;

CREATE TABLE memo_credit.account (
    phase text PRIMARY KEY CHECK (phase = 'phase107'),
    job_id uuid NOT NULL,
    source_digest text NOT NULL CHECK (source_digest ~ '^[0-9a-f]{64}$'),
    history_digest text NOT NULL CHECK (history_digest ~ '^[0-9a-f]{64}$'),
    history_priced bigint NOT NULL CHECK (history_priced >= 0),
    history_settled bigint NOT NULL CHECK (history_settled >= history_priced),
    history_outstanding bigint NOT NULL CHECK (history_outstanding >= 0),
    history_uncertain bigint NOT NULL CHECK (history_uncertain >= 0),
    legacy_headroom bigint NOT NULL CHECK (legacy_headroom >= 0),
    allowed_items text[] NOT NULL CHECK (cardinality(allowed_items) BETWEEN 1 AND 5),
    request_limits jsonb NOT NULL CHECK (jsonb_typeof(request_limits) = 'object'),
    not_before timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at > not_before),
    revision bigint NOT NULL DEFAULT 0,
    CHECK (history_settled + history_outstanding + history_uncertain + legacy_headroom <= 2000000000)
);

CREATE TABLE memo_credit.reservation (
    phase text NOT NULL REFERENCES memo_credit.account(phase),
    item text NOT NULL CHECK (item ~ '^[0-9a-f]{64}$'),
    purpose text NOT NULL CHECK (purpose IN ('primary', 'moderation')),
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{64}$'),
    allowance bigint NOT NULL CHECK (allowance BETWEEN 1 AND 250000000),
    claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (phase, item, purpose),
    UNIQUE (phase, request_digest)
);

CREATE TABLE memo_credit.receipt (
    phase text NOT NULL,
    item text NOT NULL,
    purpose text NOT NULL,
    verified boolean NOT NULL,
    provider_readable boolean NOT NULL,
    response_id text UNIQUE,
    priced bigint,
    upper_cost bigint,
    audit_digest text NOT NULL CHECK (audit_digest ~ '^[0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (phase, item, purpose),
    FOREIGN KEY (phase, item, purpose) REFERENCES memo_credit.reservation(phase, item, purpose),
    CHECK ((verified AND response_id ~ '^resp_[A-Za-z0-9_-]+$' AND response_id IS NOT NULL
        AND priced IS NOT NULL AND upper_cost IS NOT NULL AND priced >= 0 AND upper_cost >= priced)
        OR (NOT verified AND response_id IS NULL AND priced IS NULL AND upper_cost IS NULL AND NOT provider_readable))
);

CREATE FUNCTION memo_credit.balance() RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = '' AS $$
    WITH usage AS (
        SELECT coalesce(sum(t.priced) FILTER (WHERE t.verified), 0) AS priced,
               coalesce(sum(t.upper_cost) FILTER (WHERE t.verified), 0) AS settled,
               coalesce(sum(r.allowance) FILTER (WHERE t.item IS NULL), 0) AS outstanding,
               coalesce(sum(r.allowance) FILTER (WHERE NOT t.verified), 0) AS uncertain
          FROM memo_credit.reservation r
          LEFT JOIN memo_credit.receipt t USING (phase, item, purpose)
         WHERE r.phase = 'phase107'
    )
    SELECT pg_catalog.jsonb_build_object(
        'history_digest', a.history_digest,
        'settled_upper_nusd', a.history_settled + u.settled,
        'priced_nusd', a.history_priced + u.priced,
        'outstanding_nusd', a.history_outstanding + u.outstanding,
        'uncertain_nusd', a.history_uncertain + u.uncertain,
        'legacy_headroom_nusd', a.legacy_headroom,
        'phase107_commitment_nusd', u.settled + u.outstanding + u.uncertain,
        'phase107_remaining_nusd', 250000000 - u.settled - u.outstanding - u.uncertain,
        'pilot_remaining_nusd', 2000000000 - a.history_settled - a.history_outstanding
            - a.history_uncertain - a.legacy_headroom - u.settled - u.outstanding - u.uncertain
    ) FROM memo_credit.account a, usage u WHERE a.phase = 'phase107';
$$;

CREATE FUNCTION memo_credit.claim(
    bound_job uuid, bound_digest text, item_key text, request_purpose text,
    body_digest text, proposed bigint
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    a memo_credit.account;
    b jsonb;
    request_limit text;
BEGIN
    -- The write serializes this allocation with all claims and settlements.
    -- Stronger transaction snapshots abort on a conflicting writer.
    UPDATE memo_credit.account SET revision = revision + 1 WHERE phase = 'phase107' RETURNING * INTO a;
    IF NOT FOUND OR a.job_id IS DISTINCT FROM bound_job OR a.source_digest IS DISTINCT FROM bound_digest
        OR (item_key = ANY(a.allowed_items)) IS NOT TRUE
        OR request_purpose IS NULL OR request_purpose NOT IN ('primary', 'moderation')
        OR proposed IS NULL OR proposed < 1 OR proposed > 250000000
        OR clock_timestamp() NOT BETWEEN a.not_before AND a.expires_at THEN
        RAISE EXCEPTION 'CREDIT_SCOPE_DENIED';
    END IF;
    request_limit := a.request_limits #>> ARRAY[item_key, request_purpose];
    IF (request_limit ~ '^[0-9]{1,9}$') IS NOT TRUE OR proposed > request_limit::bigint THEN
        RAISE EXCEPTION 'CREDIT_REQUEST_CAP_EXCEEDED';
    END IF;
    IF request_purpose = 'moderation' AND NOT EXISTS (
        SELECT 1 FROM memo_credit.receipt
        WHERE phase = a.phase AND item = item_key AND purpose = 'primary' AND verified AND provider_readable
    ) THEN
        RAISE EXCEPTION 'CREDIT_PRIMARY_RECEIPT_REQUIRED';
    END IF;
    SELECT memo_credit.balance() INTO b;
    IF proposed > (b ->> 'pilot_remaining_nusd')::bigint
        OR proposed > (b ->> 'phase107_remaining_nusd')::bigint THEN
        RAISE EXCEPTION 'CREDIT_BUDGET_EXHAUSTED';
    END IF;
    INSERT INTO memo_credit.reservation(phase, item, purpose, request_digest, allowance)
        VALUES (a.phase, item_key, request_purpose, body_digest, proposed);
    RETURN true;
END;
$$;

CREATE FUNCTION memo_credit.settle(
    item_key text, request_purpose text, is_verified boolean, is_readable boolean,
    provider_id text, priced_nusd bigint, upper_nusd bigint, receipt_digest text
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
DECLARE
    reserved bigint;
BEGIN
    UPDATE memo_credit.account SET revision = revision + 1 WHERE phase = 'phase107';
    SELECT allowance INTO reserved FROM memo_credit.reservation
        WHERE phase = 'phase107' AND item = item_key AND purpose = request_purpose;
    IF NOT FOUND OR (is_verified AND upper_nusd > reserved) THEN
        RAISE EXCEPTION 'CREDIT_INVALID_SETTLEMENT';
    END IF;
    INSERT INTO memo_credit.receipt(phase, item, purpose, verified, provider_readable, response_id, priced, upper_cost, audit_digest)
        VALUES ('phase107', item_key, request_purpose, is_verified, is_readable, provider_id, priced_nusd, upper_nusd, receipt_digest);
    RETURN true;
END;
$$;

REVOKE ALL ON ALL FUNCTIONS IN SCHEMA memo_credit FROM PUBLIC;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA memo_credit TO memo_phase107_worker;
COMMIT;
