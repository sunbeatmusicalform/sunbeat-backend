"""Notify the commercial inbox, with a bounded reprocessing window."""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.services.email import send_public_lead_email

logger = logging.getLogger("sunbeat.commercial_notification")


def notify_commercial_lead(database: Any, lead_id: str, recipient: str) -> str:
    """Process at most one leased attempt and report the persisted outcome."""
    try:
        claims = database.rpc("claim_commercial_notification", {"p_lead_id": lead_id}).execute().data
    except Exception as exc:
        logger.error("Commercial claim failed id=%s error=%s", lead_id, type(exc).__name__)
        return "pending"
    if not claims:
        return "skipped"

    lead = claims[0]
    attempt = lead["commercial_notify_attempts"]
    details = lead["commercial_context"]
    changes: dict[str, str | None] = {"delivery_status": "failed", "delivery_error": "ProviderError"}
    try:
        response = send_public_lead_email(
            lead_type="enterprise", name=lead["name"], email=lead["email"], company=lead["company"],
            message=f"{details['interest']}\n{lead['message']}", recipient=recipient, reference=lead_id,
        )
        provider_id = response.get("provider_message_id")
        if not provider_id:
            raise RuntimeError("Missing provider confirmation")
        changes = {
            "delivery_status": "delivered", "delivery_error": None, "provider_message_id": provider_id,
            "delivered_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        logger.error("Commercial notification failed id=%s error=%s", lead_id, type(exc).__name__)

    try:
        updated = (database.table("public_leads").update(changes)
                   .eq("id", lead_id).eq("commercial_notify_attempts", attempt).execute())
        return str(changes["delivery_status"]) if updated.data else "pending"
    except Exception as exc:
        logger.error("Commercial status update failed id=%s error=%s", lead_id, type(exc).__name__)
        return "pending"
