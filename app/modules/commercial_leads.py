"""Capture conversation requests without changing public leads already in use."""
from __future__ import annotations

import hmac
import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field, UUID4

from app.core.config import settings
from app.core.database import supabase
from app.services.email import send_public_lead_email
from app.services.rate_limit import enforce_rate_limit

router = APIRouter(prefix="/public/commercial", tags=["public"])
logger = logging.getLogger("sunbeat.commercial_leads")


class Attribution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    utm_source: str | None = Field(None, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")
    utm_medium: str | None = Field(None, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")
    utm_campaign: str | None = Field(None, max_length=80, pattern=r"^[a-zA-Z0-9_.-]+$")


class ConversationLead(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: UUID4
    name: str = Field(min_length=2, max_length=120)
    email: EmailStr = Field(max_length=254)
    company: str | None = Field(None, max_length=160)
    phone: str | None = Field(None, min_length=7, max_length=30, pattern=r"^\+?[\d ()-]+$")
    interest: Literal["platform", "consulting", "both"]
    challenge: str = Field(min_length=10, max_length=1500)
    consent: Literal[True]
    locale: Literal["pt-BR", "en"]
    source: Literal["institutional", "consulting"]
    attribution: Attribution = Field(default_factory=Attribution)
    website: str = Field("", max_length=120)


@router.post("/leads", status_code=202)
def capture_conversation(payload: ConversationLead, request: Request):
    token = settings.COMMERCIAL_LEADS_PROXY_TOKEN
    recipient = settings.COMMERCIAL_LEADS_NOTIFY_TO
    supplied = request.headers.get("x-commercial-proxy-token", "").encode()
    if not token or not recipient or not hmac.compare_digest(supplied, token.encode()):
        raise HTTPException(status_code=404, detail="Conversation form unavailable.")

    if payload.website:
        return {"ok": True}

    email = str(payload.email).lower()
    # Use the shared persistent limiter and avoid trusting a client forwarding header.
    enforce_rate_limit(request, scope="commercial-lead:network", limit=40,
                       window_seconds=600, database=supabase)
    enforce_rate_limit(request, scope="commercial-lead:email", limit=3,
                       window_seconds=600, subject=email, database=supabase)

    lead_id = str(payload.request_id)
    record = {
        "id": lead_id,
        "lead_type": "enterprise",
        "name": payload.name,
        "email": email,
        "company": payload.company or None,
        "message": payload.challenge,
        "locale": payload.locale,
        "delivery_status": "received",
        "commercial_context": {
            "event": "commercial_conversation_requested",
            "funnel_status": "new",
            "interest": payload.interest,
            "source": payload.source,
            "attribution": payload.attribution.model_dump(exclude_none=True),
            "phone": payload.phone,
            "notice_version": "commercial-contact-v1",
            "contact_requested_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    try:
        result = supabase.table("public_leads").insert(record).execute()
        if not result.data:
            raise RuntimeError("Missing insert confirmation")
    except Exception as exc:
        if getattr(exc, "code", None) == "23505":
            try:
                previous = supabase.table("public_leads").select("id,email,commercial_context").eq("id", lead_id).execute()
                if previous.data and previous.data[0]["email"] == email and previous.data[0]["commercial_context"]:
                    return {"ok": True, "reference": lead_id}
                raise HTTPException(status_code=422, detail="Request reference is unavailable.")
            except HTTPException:
                raise
            except Exception as lookup_error:
                logger.error("Commercial lead retry lookup failed id=%s error=%s", lead_id, type(lookup_error).__name__)
        logger.error("Commercial lead persistence failed id=%s error=%s", lead_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Could not confirm receipt.") from exc

    update = {"delivery_status": "failed", "delivery_error": "ProviderError"}
    try:
        delivery = send_public_lead_email(
            lead_type="enterprise", name=payload.name, email=email, company=payload.company,
            message=f"{payload.interest}\n{payload.challenge}",
            recipient=recipient, reference=lead_id,
        )
        provider_id = delivery.get("provider_message_id")
        if not provider_id:
            raise RuntimeError("Missing provider confirmation")
        update = {
            "delivery_status": "delivered",
            "provider_message_id": provider_id,
            "delivered_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        logger.error("Commercial lead notification failed id=%s error=%s", lead_id, type(exc).__name__)

    try:
        supabase.table("public_leads").update(update).eq("id", lead_id).execute()
    except Exception as exc:
        logger.error("Commercial lead status update failed id=%s error=%s", lead_id, type(exc).__name__)

    return {"ok": True, "reference": lead_id}
