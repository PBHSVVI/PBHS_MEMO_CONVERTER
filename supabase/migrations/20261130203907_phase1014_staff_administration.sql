alter table public.department_profiles
  drop constraint department_profiles_hod_scope_check,
  add constraint department_profiles_hod_scope_check
    check (hod_scope in ('mathematics', 'mathematical_literacy', 'fs_mathematics')),
  add column password_reset_after timestamptz;

alter table public.paper_library_summary
  drop constraint paper_library_summary_subject_scope_check,
  add constraint paper_library_summary_subject_scope_check
    check (subject_scope in ('mathematics', 'mathematical_literacy', 'fs_mathematics'));

create table memo_private.application_administrators (
  user_id uuid primary key references public.department_profiles(user_id) on delete restrict
);
revoke all on table memo_private.application_administrators from public, anon, authenticated;

create function memo_private.is_current_staff_session(p_reset_after timestamptz)
returns boolean language sql stable security definer set search_path = ''
as $$
  select p_reset_after is null or exists (
    select 1 from auth.sessions s
     where s.user_id = (select auth.uid())
       and s.id::text = (select auth.jwt() ->> 'session_id')
       and s.created_at > p_reset_after
  );
$$;
revoke all on function memo_private.is_current_staff_session(timestamptz) from public, anon, authenticated;

create or replace function memo_private.is_active_department_member()
returns boolean language sql stable security definer set search_path = ''
as $$
  select exists (
    select 1 from public.department_profiles p
     where p.user_id = (select auth.uid()) and p.active and not p.must_change_password
       and memo_private.is_current_staff_session(p.password_reset_after)
  );
$$;

create or replace function memo_private.can_write_paper(p_job_id uuid)
returns boolean language sql stable security definer set search_path = ''
as $$
  select (select memo_private.is_active_department_member()) and exists (
    select 1 from public.department_profiles p
    join public.jobs j on j.id = p_job_id
    left join public.paper_library_summary s on s.job_id = j.id
    where p.user_id = (select auth.uid())
      and (j.user_id = p.user_id or (p.role = 'hod' and p.hod_scope = s.subject_scope))
  );
$$;

alter policy "department_library_read_active_staff" on public.paper_library_summary
  using (
    (select memo_private.is_active_department_member())
    and subject_scope in ('mathematics', 'mathematical_literacy', 'fs_mathematics')
  );

create or replace function public.pbhs_first_login_status()
returns text language sql stable security definer set search_path = ''
as $$
  select coalesce((
    select case when p.must_change_password then 'password_change_required' else 'ready' end
      from public.department_profiles p
     where p.user_id = (select auth.uid()) and p.active
       and memo_private.is_current_staff_session(p.password_reset_after)
  ), 'unavailable');
$$;

create function public.pbhs_is_application_administrator()
returns boolean language sql stable security definer set search_path = ''
as $$
  select (select memo_private.is_active_department_member()) and exists (
    select 1 from memo_private.application_administrators
     where user_id = (select auth.uid())
  );
$$;
revoke all on function public.pbhs_is_application_administrator() from public, anon;
grant execute on function public.pbhs_is_application_administrator() to authenticated;

create function public.pbhs_finish_staff_reset(p_user_id uuid, p_started_at timestamptz)
returns boolean language plpgsql security definer set search_path = ''
as $$
begin
  update public.department_profiles set password_reset_after = clock_timestamp()
   where user_id = p_user_id and updated_at = p_started_at and password_reset_after = 'infinity';
  return found;
end;
$$;
revoke all on function public.pbhs_finish_staff_reset(uuid, timestamptz) from public, anon, authenticated;
grant execute on function public.pbhs_finish_staff_reset(uuid, timestamptz) to service_role;

-- Bind first-login completion to the reset generation observed when the
-- password was updated. An older request cannot clear a newer reset.
create function public.pbhs_complete_initial_password_change(p_user_id uuid, p_reset_after timestamptz)
returns boolean language plpgsql security definer set search_path = ''
as $$
begin
  update public.department_profiles set must_change_password = false
   where user_id = p_user_id and active and must_change_password
     and password_reset_after is not distinct from p_reset_after;
  return found;
end;
$$;
revoke all on function public.pbhs_complete_initial_password_change(uuid, timestamptz)
  from public, anon, authenticated;
grant execute on function public.pbhs_complete_initial_password_change(uuid, timestamptz) to service_role;
create or replace function public.pbhs_complete_initial_password_change(p_user_id uuid)
returns boolean language plpgsql security definer set search_path = ''
as $$
begin
  update public.department_profiles set must_change_password = false
   where user_id = p_user_id and active and must_change_password and password_reset_after is null;
  return found;
end;
$$;

create function memo_private.protect_administrator()
returns trigger language plpgsql security definer set search_path = ''
as $$
begin
  if exists (select 1 from memo_private.application_administrators where user_id = old.user_id)
     and (not new.active or new.must_change_password or new.email is distinct from old.email
          or new.password_reset_after is distinct from old.password_reset_after) then
    raise exception 'administrator_access_protected';
  end if;
  return new;
end;
$$;
revoke all on function memo_private.protect_administrator() from public, anon, authenticated;
create trigger protect_administrator before update on public.department_profiles
  for each row execute function memo_private.protect_administrator();

-- Keep profile email in sync with Auth, including admin-initiated changes.
-- Changing the admin's own email is rejected by the profile trigger in the
-- same transaction.
create function memo_private.sync_staff_email()
returns trigger language plpgsql security definer set search_path = ''
as $$
begin
  update public.department_profiles set email = new.email where user_id = new.id;
  return new;
end;
$$;
revoke all on function memo_private.sync_staff_email() from public, anon, authenticated;
create trigger sync_staff_email after update of email on auth.users for each row
  when (old.email is distinct from new.email) execute function memo_private.sync_staff_email();

-- Keep the existing filing contract and re-establish the first-login gate
-- when jobs are created.
drop policy "jobs_insert_own" on public.jobs;
create policy "jobs_insert_own" on public.jobs
  for insert to authenticated
  with check (
    (select memo_private.is_active_department_member())
    and (select auth.uid()) = user_id
    and status = 'queued'
    and filing_contract_version = '1.0'
  );
