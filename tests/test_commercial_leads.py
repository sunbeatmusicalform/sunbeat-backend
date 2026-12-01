from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules import commercial_leads
from app.services import commercial_notification
from test_public_leads import _FakeSupabase, _Query


class Duplicate(Exception):
    code = "23505"


class CommercialQuery(_Query):
    def select(self, _columns):
        return self

    def execute(self):
        if self.operation == "insert":
            if self.owner.fail_insert:
                raise RuntimeError("storage unavailable")
            if any(row["id"] == self.payload["id"] for row in self.owner.leads):
                raise Duplicate
        if self.operation == "update" and self.owner.refuse_update:
            raise RuntimeError("status unavailable")
        return super().execute()


class CommercialDb(_FakeSupabase):
    fail_insert = False
    refuse_update = False

    def __init__(self):
        super().__init__()
        self.claimed = set()
        self.rate_calls = []

    def rpc(self, name, payload):
        if name == "consume_public_rate_limit":
            self.rate_calls.append(payload)
            return super().rpc(name, payload)
        assert name == "claim_commercial_notification"
        lead_id = payload["p_lead_id"]

        def claim():
            for row in self.leads:
                if row["id"] == lead_id and row["delivery_status"] != "delivered" and lead_id not in self.claimed:
                    self.claimed.add(lead_id)
                    row["commercial_notify_attempts"] = row.get("commercial_notify_attempts", 0) + 1
                    return SimpleNamespace(data=[deepcopy(row)])
            return SimpleNamespace(data=[])
        return SimpleNamespace(execute=claim)

    def table(self, name):
        assert name == "public_leads"
        return CommercialQuery(self)


def setup(monkeypatch):
    db = CommercialDb()
    monkeypatch.setattr(commercial_leads, "supabase", db)
    monkeypatch.setattr(commercial_leads.settings, "COMMERCIAL_LEADS_ENABLED", True)
    monkeypatch.setattr(commercial_leads.settings, "COMMERCIAL_LEADS_PROXY_TOKEN", "synthetic-proxy-token")
    monkeypatch.setattr(commercial_leads.settings, "COMMERCIAL_LEADS_NOTIFY_TO", "inbox@example.com")
    monkeypatch.setattr(commercial_leads.settings, "INTERNAL_ADMIN_TOKEN", "qa-rate-limit")
    app = FastAPI()
    app.include_router(commercial_leads.router)
    client = TestClient(app)
    payload = dict(request_id=str(uuid4()), name="Equipe Exemplo", email="demo@example.com",
                   interest="consulting", challenge="Organizar pedidos de sinalização.",
                   consent=True, locale="pt-BR", source="consulting",
                   attribution={"utm_source": "editorial", "utm_campaign": "exemplo"})
    return client, db, payload


def send(client, body, headers=None):
    return client.post("/public/commercial/leads", json=body, headers=headers or {
        "x-commercial-proxy-token": "synthetic-proxy-token"
    })


def test_persistence_notification_attribution_and_transport_retry(monkeypatch):
    client, db, payload = setup(monkeypatch)
    calls = []
    def notify(**data):
        calls.append(data)
        assert len(db.leads) == 1
        return {"provider_message_id": "test-provider-id"}

    monkeypatch.setattr(commercial_notification, "send_public_lead_email", notify)
    first = send(client, payload)
    replay = send(client, payload)
    assert first.status_code == replay.status_code == 202
    assert first.json() == replay.json() == {"ok": True, "reference": payload["request_id"]}
    assert len(calls) == len(db.leads) == 1
    assert calls[0]["recipient"] == "inbox@example.com"
    assert calls[0]["reference"] == payload["request_id"]
    assert db.leads[0]["delivery_status"] == "delivered"
    context = db.leads[0]["commercial_context"]
    assert context["attribution"] == payload["attribution"]
    assert context["interest"] == "consulting"
    assert context["event"] == "commercial_conversation_requested"


def test_failures_keep_distinction_between_unreceived_and_pending(monkeypatch):
    client, db, payload = setup(monkeypatch)
    def unavailable(**_):
        raise RuntimeError("fake provider outage")

    monkeypatch.setattr(commercial_notification, "send_public_lead_email", unavailable)
    db.fail_insert = True
    assert send(client, payload).status_code == 503
    assert not db.leads
    db.fail_insert = False
    assert send(client, payload).status_code == 202
    assert db.leads[0]["delivery_status"] == "failed"
    assert db.leads[0]["delivery_error"] == "ProviderError"


def test_consent_validation_abuse_and_direct_calls(monkeypatch):
    client, db, payload = setup(monkeypatch)
    assert send(client, {**payload, "consent": False}).status_code == 422
    assert send(client, {**payload, "email": "invalid"}).status_code == 422
    assert send(client, payload, {"x-commercial-proxy-token": "wrong"}).status_code == 404
    assert send(client, {**payload, "website": "https://spam.example.com"}).json() == {"ok": True}
    db.rate_allowed = False
    assert send(client, payload).status_code == 429
    assert not db.leads


def test_retry_after_provider_failure_and_no_repeat_after_delivery(monkeypatch):
    client, db, payload = setup(monkeypatch)
    attempts = []

    def notify(**data):
        attempts.append(data["reference"])
        if len(attempts) == 1:
            raise RuntimeError("temporary outage")
        return {"provider_message_id": "provider-accepted"}

    monkeypatch.setattr(commercial_notification, "send_public_lead_email", notify)
    assert send(client, payload).status_code == 202
    reference = payload["request_id"]
    assert commercial_notification.notify_commercial_lead(db, reference, "inbox@example.com") == "skipped"
    db.claimed.clear()  # The database enforces the timed lease in the SQL test.
    assert commercial_notification.notify_commercial_lead(db, reference, "inbox@example.com") == "delivered"
    db.claimed.clear()
    assert commercial_notification.notify_commercial_lead(db, reference, "inbox@example.com") == "skipped"
    assert attempts == [reference, reference]


def test_provider_acceptance_with_lost_persistence_uses_same_reference(monkeypatch):
    client, db, payload = setup(monkeypatch)
    attempts = []

    def notify(**data):
        attempts.append(data["reference"])
        return {"provider_message_id": "same-provider-id"}

    monkeypatch.setattr(commercial_notification, "send_public_lead_email", notify)
    reference = payload["request_id"]
    db.refuse_update = True
    assert send(client, payload).status_code == 202
    assert db.leads[0]["delivery_status"] == "received"
    db.refuse_update = False
    db.claimed.clear()
    assert commercial_notification.notify_commercial_lead(db, reference, "inbox@example.com") == "delivered"
    assert attempts == [reference, reference]
    assert db.leads[0]["provider_message_id"] == "same-provider-id"


def test_proxy_quotas_do_not_share_the_visitors_email_bucket(monkeypatch):
    client, db, payload = setup(monkeypatch)
    monkeypatch.setattr(commercial_notification, "send_public_lead_email", lambda **_: {"provider_message_id": "ok"})
    flags = {"x-commercial-proxy-token": "synthetic-proxy-token"}
    assert send(client, payload, {**flags, "x-forwarded-for": "198.51.100.27"}).status_code == 202
    assert [call["p_scope"] for call in db.rate_calls] == ["commercial-lead:aggregate", "commercial-lead:email"]
    email_key = db.rate_calls[-1]["p_identifier_hash"]
    db.rate_calls.clear()
    assert send(client, {**payload, "request_id": str(uuid4()), "email": "other@example.com"},
                {**flags, "x-commercial-client-key": "a" * 64}).status_code == 202
    assert [call["p_scope"] for call in db.rate_calls] == [
        "commercial-lead:aggregate", "commercial-lead:client", "commercial-lead:email",
    ]
    assert db.rate_calls[-1]["p_identifier_hash"] != email_key
    db.rate_calls.clear()
    assert send(client, payload, flags).status_code == 202
    assert [call["p_scope"] for call in db.rate_calls] == ["commercial-lead:aggregate"]


def test_commercial_flow_is_disabled_by_default(monkeypatch):
    client, db, payload = setup(monkeypatch)
    monkeypatch.setattr(commercial_leads.settings, "COMMERCIAL_LEADS_ENABLED", False)
    assert send(client, payload).status_code == 404
    assert not db.leads
