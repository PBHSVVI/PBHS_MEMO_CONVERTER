-- Extend the installed rolling ledger. The legacy trial binding, opening
-- balances and historical reservations/receipts remain intact.
create table memo_credit.staff_release (
    singleton boolean primary key default true check (singleton),
    enabled_after timestamptz not null,
    worker_digest text not null check (worker_digest ~ '^[0-9a-f]{64}$'),
    mode text not null check (mode in ('disabled', 'qualification', 'staff')),
    qualification_email text,
    qualification_digest text check (qualification_digest ~ '^[0-9a-f]{64}$'),
    check (mode <> 'qualification' or
        (qualification_email ~ '^phase1015-[a-f0-9]+@boyshigh\.com$' and qualification_digest is not null))
);

create table memo_credit.staff_authorization (
    job_id uuid primary key references public.jobs(id),
    owner_id uuid not null references public.department_profiles(user_id),
    source_path text not null,
    source_digest text not null check (source_digest ~ '^[0-9a-f]{64}$'),
    authorised_at timestamptz not null default clock_timestamp()
);

alter table memo_credit.reservation
    add column staff_job_id uuid references memo_credit.staff_authorization(job_id);
create index reservation_staff_job_idx on memo_credit.reservation(staff_job_id) where staff_job_id is not null;
revoke all on memo_credit.staff_release, memo_credit.staff_authorization from public, anon, authenticated, service_role;

create function memo_credit.staff_worker() returns memo_credit.staff_release
language plpgsql stable security invoker set search_path = '' as $$
declare
    config memo_credit.staff_release;
    token text := coalesce(nullif(current_setting('request.headers', true), ''), '{}')::jsonb
        ->> 'x-pbhs-staff-luna-worker';
begin
    select * into config from memo_credit.staff_release where singleton;
    if not found or token is null or token !~ '^[0-9a-f]{64}$'
        or encode(sha256(convert_to(token, 'UTF8')), 'hex') is distinct from config.worker_digest then
        raise exception 'STAFF_CREDIT_WORKER_DENIED' using errcode = '42501';
    end if;
    return config;
end;
$$;

-- Without a digest this is a read-only route decision. A matching source
-- read in the worker binds the actual bytes once, before any provider call.
create function public.pbhs_staff_luna_scope(bound_job uuid, bound_digest text default null) returns boolean
language plpgsql security definer set search_path = '' as $$
declare
    config memo_credit.staff_release := memo_credit.staff_worker();
    job public.jobs;
    binding memo_credit.staff_authorization;
begin
    select * into strict job from public.jobs where id = bound_job;
    if config.mode = 'disabled' or job.created_at < config.enabled_after
        or job.filing_contract_version is distinct from '1.0'
        or job.source_mime is distinct from 'application/pdf'
        or (config.mode = 'qualification' and not exists (
            select 1 from auth.users u where u.id = job.user_id and lower(u.email) = config.qualification_email
        )) then
        -- Never reroute an enrolled job into the unrelated legacy pipeline.
        if exists (select 1 from memo_credit.staff_authorization where job_id = bound_job) then
            raise exception 'STAFF_LUNA_SCOPE_PAUSED';
        end if;
        return false;
    end if;
    if not exists (select 1 from public.department_profiles p
                       where p.user_id = job.user_id and p.active and not p.must_change_password)
        or job.source_path is null
        or split_part(job.source_path, '/', 1) is distinct from job.user_id::text
        or split_part(job.source_path, '/', 2) is distinct from job.id::text
        or split_part(job.source_path, '/', 3) is distinct from 'source'
        or not exists (select 1 from storage.objects o where o.bucket_id = 'memo-files' and o.name = job.source_path)
        or job.dispatched_at is null or job.attempt_count < 1 then
        raise exception 'STAFF_LUNA_SCOPE_DENIED' using errcode = '42501';
    end if;
    if bound_digest is null then
        return job.status = 'dispatched';
    end if;
    if job.status is distinct from 'processing' or bound_digest !~ '^[0-9a-f]{64}$'
        or (job.source_sha256 is not null and job.source_sha256 is distinct from bound_digest)
        or (config.mode = 'qualification' and bound_digest is distinct from config.qualification_digest) then
        raise exception 'STAFF_LUNA_SOURCE_MISMATCH' using errcode = '42501';
    end if;
    if config.mode = 'qualification' and not exists (
        select 1 from memo_credit.staff_authorization where job_id = bound_job
    ) then
        perform 1 from memo_credit.staff_release where singleton for update;
        if exists (select 1 from memo_credit.staff_authorization where owner_id = job.user_id and job_id <> bound_job) then
            raise exception 'STAFF_LUNA_QUALIFICATION_ALREADY_BOUND';
        end if;
    end if;
    insert into memo_credit.staff_authorization(job_id, owner_id, source_path, source_digest)
        values (job.id, job.user_id, job.source_path, bound_digest)
        on conflict (job_id) do nothing;
    select * into strict binding from memo_credit.staff_authorization where job_id = bound_job;
    if (binding.owner_id, binding.source_path, binding.source_digest)
        is distinct from (job.user_id, job.source_path, bound_digest) then
        raise exception 'STAFF_LUNA_SOURCE_MISMATCH' using errcode = '42501';
    end if;
    return true;
end;
$$;

-- During qualification, only the disposable account dispatches the
-- candidate branch. The normal production ref remains the default.
create function public.pbhs_staff_luna_qualification_ref(p_owner uuid) returns text
language sql stable security definer set search_path = '' as $$
    select 'codex/phase-10-15-converter'
      from memo_credit.staff_release c
      join auth.users u on lower(u.email) = c.qualification_email
     where c.singleton and c.mode = 'qualification' and u.id = p_owner;
$$;

create function public.pbhs_staff_luna_balance() returns jsonb
language plpgsql security definer set search_path = '' as $$
begin
    perform memo_credit.staff_worker();
    return memo_credit.balance();
end;
$$;

create function public.pbhs_staff_luna_claim(
    bound_job uuid, bound_digest text, item_key text, request_purpose text, body_digest text, proposed bigint
) returns boolean language plpgsql security definer set search_path = '' as $$
declare
    binding memo_credit.staff_authorization;
    remaining jsonb;
    predecessor text;
begin
    perform memo_credit.staff_worker();
    -- The account row serialises both legacy and staff claims/settlements.
    update memo_credit.account set revision = revision + 1 where phase = 'phase107';
    if not found then raise exception 'STAFF_CREDIT_ACCOUNT_UNAVAILABLE'; end if;
    select * into strict binding from memo_credit.staff_authorization where job_id = bound_job;
    if bound_digest is distinct from binding.source_digest or not public.pbhs_staff_luna_scope(bound_job, bound_digest)
        or request_purpose is null or request_purpose not in ('primary', 'moderation', 'verification')
        or proposed is null or proposed not between 1 and 30000000 then
        raise exception 'STAFF_CREDIT_SCOPE_DENIED' using errcode = '42501';
    end if;
    predecessor := case request_purpose when 'moderation' then 'primary' when 'verification' then 'moderation' end;
    if predecessor is not null and not exists (
        select 1 from memo_credit.receipt t join memo_credit.reservation r using (phase, item, purpose)
         where t.phase = 'phase107' and t.item = item_key and t.purpose = predecessor
           and t.verified and t.provider_readable and r.staff_job_id = bound_job
    ) then
        raise exception 'STAFF_CREDIT_PREREQUISITE_NOT_SETTLED';
    end if;
    remaining := memo_credit.balance();
    if proposed > coalesce((remaining ->> 'pilot_remaining_nusd')::bigint, 0)
        or proposed > coalesce((remaining ->> 'phase107_remaining_nusd')::bigint, 0) then
        raise exception 'STAFF_CREDIT_BUDGET_EXHAUSTED';
    end if;
    if exists (select 1 from memo_credit.staff_release where singleton and mode = 'qualification')
       and (select coalesce(sum(allowance), 0) from memo_credit.reservation where staff_job_id = bound_job)
               + proposed > 100000000 then
        raise exception 'STAFF_CREDIT_QUALIFICATION_CAP';
    end if;
    insert into memo_credit.reservation(phase, item, purpose, request_digest, allowance, staff_job_id)
        values ('phase107', item_key, request_purpose, body_digest, proposed, bound_job);
    return true;
end;
$$;

-- Complete a previously authorised reservation even if an account was
-- deactivated after its request started. A settlement never makes a new call.
create function public.pbhs_staff_luna_settle(
    bound_job uuid, item_key text, request_purpose text, is_verified boolean, is_readable boolean,
    provider_id text, priced_nusd bigint, upper_nusd bigint, receipt_digest text
) returns boolean language plpgsql security definer set search_path = '' as $$
begin
    perform memo_credit.staff_worker();
    if not exists (select 1 from memo_credit.reservation
      where phase = 'phase107' and item = item_key and purpose = request_purpose and staff_job_id = bound_job) then
        raise exception 'STAFF_CREDIT_SETTLEMENT_DENIED' using errcode = '42501';
    end if;
    return memo_credit.settle(item_key, request_purpose, is_verified, is_readable, provider_id, priced_nusd, upper_nusd, receipt_digest);
end;
$$;

revoke all on function memo_credit.staff_worker() from public, anon, authenticated, service_role;
revoke all on function public.pbhs_staff_luna_scope(uuid,text), public.pbhs_staff_luna_balance(),
    public.pbhs_staff_luna_claim(uuid,text,text,text,text,bigint),
    public.pbhs_staff_luna_settle(uuid,text,text,boolean,boolean,text,bigint,bigint,text),
    public.pbhs_staff_luna_qualification_ref(uuid)
    from public, anon, authenticated, service_role;
grant execute on function public.pbhs_staff_luna_scope(uuid,text), public.pbhs_staff_luna_balance(),
    public.pbhs_staff_luna_claim(uuid,text,text,text,text,bigint),
    public.pbhs_staff_luna_settle(uuid,text,text,boolean,boolean,text,bigint,bigint,text),
    public.pbhs_staff_luna_qualification_ref(uuid) to service_role;
