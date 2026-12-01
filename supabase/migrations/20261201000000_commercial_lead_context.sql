-- Additive metadata for the existing service-role-only lead inbox.
alter table public.public_leads
  add column if not exists commercial_context jsonb;

comment on column public.public_leads.commercial_context is
  'Attribution, interest and contact request context. Restricted to the existing service-role inbox.';
