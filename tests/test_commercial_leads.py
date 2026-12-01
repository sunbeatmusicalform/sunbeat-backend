from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules import commercial_leads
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
        return super().execute()


class CommercialDb(_FakeSupabase):
    fail_insert = False

    def table(self, name):
        assert name == "public_leads"
        return CommercialQuery(self)


def setup(monkeypatch):
    db = CommercialDb()
    monkeypatch.setattr(commercial_leads, "supabase", db)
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

    monkeypatch.setattr(commercial_leads, "send_public_lead_email", notify)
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

    monkeypatch.setattr(commercial_leads, "send_public_lead_email", unavailable)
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
