-- Isolated Phase 10.7 activation. Substitute the SHA-256 of the isolated worker token.
BEGIN;

CREATE FUNCTION memo_credit.authorize_https() RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE
    worker_token text := coalesce(nullif(current_setting('request.headers', true), ''), '{}')::jsonb
        ->> 'x-pbhs-phase107-worker';
BEGIN
    IF current_user <> 'service_role' OR worker_token IS NULL OR length(worker_token) <> 64
       OR encode(sha256(convert_to(worker_token, 'UTF8')), 'hex') <> 'PHASE107_WORKER_DIGEST' THEN
        RAISE EXCEPTION 'CREDIT_WORKER_DENIED' USING ERRCODE = '42501';
    END IF;
END;
$$;

CREATE FUNCTION public.pbhs_phase107_balance() RETURNS jsonb
LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
BEGIN
    PERFORM memo_credit.authorize_https();
    RETURN memo_credit.balance();
END;
$$;

CREATE FUNCTION public.pbhs_phase107_claim(
    bound_job uuid, bound_digest text, item_key text, request_purpose text, body_digest text, proposed bigint
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
BEGIN
    PERFORM memo_credit.authorize_https();
    RETURN memo_credit.claim(bound_job, bound_digest, item_key, request_purpose, body_digest, proposed);
END;
$$;

CREATE FUNCTION public.pbhs_phase107_settle(
    item_key text, request_purpose text, is_verified boolean, is_readable boolean,
    provider_id text, priced_nusd bigint, upper_nusd bigint, receipt_digest text
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
BEGIN
    PERFORM memo_credit.authorize_https();
    RETURN memo_credit.settle(item_key, request_purpose, is_verified, is_readable,
                              provider_id, priced_nusd, upper_nusd, receipt_digest);
END;
$$;

REVOKE ALL ON FUNCTION memo_credit.authorize_https() FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.pbhs_phase107_balance() FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.pbhs_phase107_claim(uuid, text, text, text, text, bigint)
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON FUNCTION public.pbhs_phase107_settle(text, text, boolean, boolean, text, bigint, bigint, text)
    FROM PUBLIC, anon, authenticated, service_role;

GRANT USAGE ON SCHEMA memo_credit TO service_role;
GRANT EXECUTE ON FUNCTION memo_credit.authorize_https(), memo_credit.balance(),
    memo_credit.claim(uuid, text, text, text, text, bigint),
    memo_credit.settle(text, text, boolean, boolean, text, bigint, bigint, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.pbhs_phase107_balance(),
    public.pbhs_phase107_claim(uuid, text, text, text, text, bigint),
    public.pbhs_phase107_settle(text, text, boolean, boolean, text, bigint, bigint, text) TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
