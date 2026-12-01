"""Show pending protocol IDs, or retry only explicitly selected IDs."""
from __future__ import annotations

import argparse
from uuid import UUID

from app.core.config import settings
from app.core.database import supabase
from app.services.commercial_notification import notify_commercial_lead


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", action="append", type=UUID, default=[])
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--expected-recipient")
    args = parser.parse_args()
    service_database = settings.SUPABASE_SERVICE_ROLE_KEY or getattr(settings, "DATABASE_URL", None)
    if args.send:
        recipient = settings.COMMERCIAL_LEADS_NOTIFY_TO
        if (not settings.COMMERCIAL_LEADS_ENABLED or not service_database
                or not recipient or recipient != args.expected_recipient or not args.reference):
            parser.error("sending requires enabled capture, service credentials, a confirmed recipient and explicit references")
        if len(args.reference) > 20:
            parser.error("select at most 20 references per run")
        for reference in dict.fromkeys(args.reference):
            result = notify_commercial_lead(supabase, str(reference), recipient)
            print(reference, result)
        return
    if not service_database:
        parser.error("a service credential is required to inspect the commercial queue")
    query = (
        supabase.table("public_leads")
        .select("id,created_at,delivery_status,commercial_notify_attempts")
        .not_.is_("commercial_context", "null").in_("delivery_status", ["received", "failed"])
        .order("created_at").limit(100)
    )
    if args.reference:
        query = query.in_("id", [str(reference) for reference in args.reference])
    for row in query.execute().data:
        print(row["id"], row["created_at"], row["delivery_status"], row["commercial_notify_attempts"])


if __name__ == "__main__":
    main()
