-- Phase 10.8 adds an optional verification after a settled, readable moderation.
-- Historical reservations, receipts, balances, ceilings and authentication stay in place.
BEGIN;
ALTER TABLE memo_credit.reservation DROP CONSTRAINT reservation_purpose_check,
    ADD CONSTRAINT reservation_purpose_check CHECK (purpose IN ('primary', 'moderation', 'verification'));

CREATE OR REPLACE FUNCTION memo_credit.claim(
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
        OR request_purpose IS NULL OR request_purpose NOT IN ('primary', 'moderation', 'verification')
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
    IF request_purpose = 'verification' AND NOT EXISTS (
        SELECT 1 FROM memo_credit.receipt
        WHERE phase = a.phase AND item = item_key AND purpose = 'moderation' AND verified AND provider_readable
    ) THEN
        RAISE EXCEPTION 'CREDIT_MODERATION_RECEIPT_REQUIRED';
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

COMMIT;
