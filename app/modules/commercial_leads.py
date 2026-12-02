"""Capture conversation requests without changing public leads already in use."""
from __future__ import annotations

import hmac
import logging
import re
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field, UUID4

from app.core.config import settings
from app.core.database import supabase
from app.services.commercial_notification import notify_commercial_lead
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
    if (not settings.COMMERCIAL_LEADS_ENABLED or not token or not recipient
            or not hmac.compare_digest(supplied, token.encode())):
        raise HTTPException(status_code=404, detail="Conversation form unavailable.")

    if payload.website:
        return {"ok": True}

    email = str(payload.email).lower()
    # Per-email counters work even when the proxy does not supply a client key.
    # A higher aggregate ceiling is a circuit breaker, not the visitor quota.
    client = request.headers.get("x-commercial-client-key", "")
    scopes = [("aggregate", "commercial", 300)]
    if re.fullmatch(r"[0-9a-f]{64}", client):
        scopes.append(("client", client, 35))
    for scope, identity, limit in scopes:
        enforce_rate_limit(request, scope=f"commercial-lead:{scope}", limit=limit,
                           window_seconds=600, database=supabase,
                           identity=identity, identity_secret=token)

    lead_id = str(payload.request_id)
    if _is_replay(lead_id, email):
        return {"ok": True, "reference": lead_id}
    enforce_rate_limit(request, scope="commercial-lead:email", limit=3,
                       window_seconds=600, database=supabase,
                       identity=email, identity_secret=token)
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
        sqlstate = getattr(exc, "code", None) or getattr(exc.__cause__, "sqlstate", None)
        if sqlstate == "23505" and _is_replay(lead_id, email):
            return {"ok": True, "reference": lead_id}
        logger.error("Commercial lead persistence failed id=%s error=%s", lead_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Could not confirm receipt.") from exc

    notify_commercial_lead(supabase, lead_id, recipient)
    return {"ok": True, "reference": lead_id}


def _is_replay(lead_id: str, email: str) -> bool:
    try:
        previous = (supabase.table("public_leads").select("id,email,commercial_context")
                    .eq("id", lead_id).execute()).data
    except Exception as exc:
        logger.error("Commercial replay lookup failed id=%s error=%s", lead_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Could not confirm receipt.") from exc
    if not previous:
        return False
    row = previous[0]
    if row["email"] != email or not row["commercial_context"]:
        raise HTTPException(status_code=422, detail="Request reference is unavailable.")
    return True
