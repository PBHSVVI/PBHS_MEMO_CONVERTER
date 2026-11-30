-- Phase 10.13 owner-authorized qualification limits. Apply only to the existing private ledger.
BEGIN;
ALTER TABLE memo_credit.account
    DROP CONSTRAINT account_allowed_items_check,
    ADD CONSTRAINT account_allowed_items_check CHECK (cardinality(allowed_items) BETWEEN 1 AND 30),
    DROP CONSTRAINT account_check2,
    ADD CONSTRAINT account_check2 CHECK (history_settled + history_outstanding + history_uncertain + legacy_headroom <= 4000000000);

CREATE OR REPLACE FUNCTION memo_credit.balance() RETURNS jsonb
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
        'phase107_remaining_nusd', 1000000000 - u.settled - u.outstanding - u.uncertain,
        'pilot_remaining_nusd', 4000000000 - a.history_settled - a.history_outstanding
            - a.history_uncertain - a.legacy_headroom - u.settled - u.outstanding - u.uncertain
    ) FROM memo_credit.account a, usage u WHERE a.phase = 'phase107';
$$;

COMMIT;
