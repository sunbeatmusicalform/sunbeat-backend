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
