-- A database lease prevents concurrent notifications for a single lead.
alter table public.public_leads
  add column if not exists commercial_notify_claimed_at timestamptz,
  add column if not exists commercial_notify_attempts integer not null default 0;

create index if not exists public_leads_commercial_pending_idx
  on public.public_leads (created_at, id)
  where commercial_context is not null and delivery_status in ('received', 'failed');

create or replace function public.claim_commercial_notification(p_lead_id uuid)
returns jsonb
language sql
security invoker
set search_path = ''
as $$
  with claimed as (
    update public.public_leads as lead
     set commercial_notify_claimed_at = pg_catalog.now(),
         commercial_notify_attempts = lead.commercial_notify_attempts + 1
   where lead.id = p_lead_id
     and lead.commercial_context is not null
     and lead.delivery_status in ('received', 'failed')
     and lead.created_at > pg_catalog.now() - interval '23 hours'
     and lead.commercial_notify_attempts < 5
     and (lead.commercial_notify_claimed_at is null
          or lead.commercial_notify_claimed_at <= pg_catalog.now() - interval '2 minutes')
     returning lead.id, lead.name, lead.email, lead.company, lead.message,
               lead.commercial_context, lead.commercial_notify_attempts
  )
  select coalesce(pg_catalog.jsonb_agg(pg_catalog.to_jsonb(claimed)), '[]'::jsonb)
  from claimed;
$$;

revoke all on function public.claim_commercial_notification(uuid) from public, anon, authenticated;
grant execute on function public.claim_commercial_notification(uuid) to service_role;
