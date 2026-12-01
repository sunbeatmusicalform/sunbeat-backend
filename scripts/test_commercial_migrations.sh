#!/usr/bin/env bash
set -euo pipefail
case "${COMMERCIAL_TEST_DATABASE_URL:-}" in
  postgresql://*@127.0.0.1:*/sunbeat_test) ;;
  *) echo "Expected a local disposable sunbeat_test database"; exit 2 ;;
esac
psql_test=(psql "$COMMERCIAL_TEST_DATABASE_URL" -X -v ON_ERROR_STOP=1)
"${psql_test[@]}" <<'SQL'
create role anon;
create role authenticated;
create role service_role;
SQL
"${psql_test[@]}" -f supabase/migrations/20260808125636_self_service_security.sql
"${psql_test[@]}" -f supabase/migrations/20261201000000_commercial_lead_context.sql
"${psql_test[@]}" -f supabase/migrations/20261201000100_commercial_notification_claims.sql
"${psql_test[@]}" <<'SQL'
do $$
begin
  if has_table_privilege('anon', 'public.public_leads', 'SELECT')
     or has_table_privilege('authenticated', 'public.public_leads', 'SELECT')
     or has_function_privilege('anon', 'public.claim_commercial_notification(uuid)', 'EXECUTE')
     or has_function_privilege('authenticated', 'public.claim_commercial_notification(uuid)', 'EXECUTE')
     or not has_function_privilege('service_role', 'public.claim_commercial_notification(uuid)', 'EXECUTE')
     or not (select relrowsecurity from pg_class where oid = 'public.public_leads'::regclass) then
    raise exception 'incorrect commercial privileges';
  end if;
end $$;
-- Supabase service_role bypasses RLS. Mirror that for this isolated database.
alter role service_role bypassrls;
insert into public.public_leads
(id, lead_type, name, email, locale, delivery_status, commercial_context)
values ('f4b50e89-e615-4d3e-8857-ec8613307f91','enterprise','QA','qa@example.com','en','received','{"interest":"consulting"}');
SQL
claim="select jsonb_array_length(public.claim_commercial_notification('f4b50e89-e615-4d3e-8857-ec8613307f91'));"
work_dir="$(mktemp -d)"
trap 'rm -f "$work_dir/first" "$work_dir/second"; rmdir "$work_dir"' EXIT
"${psql_test[@]}" -qAt > "$work_dir/first" <<SQL &
begin;
set local role service_role;
$claim
select pg_sleep(2);
commit;
SQL
first=$!
"${psql_test[@]}" -qAt > "$work_dir/second" <<SQL
begin;
set local role service_role;
$claim
commit;
SQL
wait "$first"
test "$(cat "$work_dir/first" "$work_dir/second" | sed '/^$/d' | sort | paste -sd, -)" = "0,1"
"${psql_test[@]}" <<'SQL'
do $$
declare
  ref uuid := 'f4b50e89-e615-4d3e-8857-ec8613307f91';
begin
  update public.public_leads set delivery_status='failed', commercial_notify_claimed_at=now()-interval '3 minutes' where id=ref;
  if not exists (select 1 from jsonb_array_elements(public.claim_commercial_notification(ref)) as claim where (claim->>'commercial_notify_attempts')::int=2) then
    raise exception 'failed lead cannot be recovered';
  end if;
  update public.public_leads set created_at=now()-interval '24 hours', commercial_notify_claimed_at=null where id=ref;
  if jsonb_array_length(public.claim_commercial_notification(ref)) != 0 then
    raise exception 'lead outside safe provider window can be retried';
  end if;
end $$;
SQL

# Rehearse canonical workspace RLS using a minimal synthetic Supabase auth contract.
"${psql_test[@]}" <<'SQL'
create schema auth;
create function auth.uid() returns uuid language sql stable
as $$ select nullif(current_setting('request.jwt.claim.sub', true),'')::uuid $$;
grant usage on schema auth to authenticated;
create table public.workspaces(slug text primary key, label text not null);
create table public.workspace_users(user_id uuid not null, workspace_slug text not null, role text not null);
insert into public.workspaces values ('qa-norte','Atlas Lunar'),('qa-sul','Mapa de Cristal');
insert into public.workspace_users values
  ('10000000-0000-4000-8000-000000000001','qa-norte','owner'),
  ('10000000-0000-4000-8000-000000000002','qa-sul','member');
SQL
"${psql_test[@]}" -f supabase/migrations/20260808192621_harden_workspace_membership_rls.sql
"${psql_test[@]}" <<'SQL'
begin;
set local role authenticated;
select set_config('request.jwt.claim.sub','10000000-0000-4000-8000-000000000001',true);
do $$
begin
  if (select array_agg(slug) from public.workspaces) is distinct from array['qa-norte'] then
    raise exception 'qa-norte can see an unexpected workspace';
  end if;
  update public.workspaces set label = 'Atlas Lunar revisado' where slug = 'qa-norte';
  if not found then raise exception 'owner cannot update own workspace'; end if;
  update public.workspaces set label = 'invalid' where slug = 'qa-sul';
  if found then raise exception 'owner can update foreign workspace'; end if;
end $$;
select set_config('request.jwt.claim.sub','10000000-0000-4000-8000-000000000002',true);
do $$
begin
  if (select array_agg(slug) from public.workspaces) is distinct from array['qa-sul'] then
    raise exception 'qa-sul can see an unexpected workspace';
  end if;
  update public.workspaces set label = 'invalid' where slug = 'qa-sul';
  if found then raise exception 'member can update workspace settings'; end if;
  if has_table_privilege('authenticated', 'public.workspace_users','INSERT') then
    raise exception 'user can create own membership';
  end if;
end $$;
rollback;
SQL
