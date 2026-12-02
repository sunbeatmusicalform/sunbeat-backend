from unittest.mock import Mock

import pytest

from app.services import email


def test_commercial_and_operational_mail_use_separate_credentials(monkeypatch):
    monkeypatch.setattr(email.settings, "RESEND_API_KEY", "fixture-operations-key")
    monkeypatch.setattr(email.settings, "RESEND_FROM_EMAIL", "operations@example.com")
    monkeypatch.setattr(email.settings, "COMMERCIAL_RESEND_API_KEY", "fixture-commercial-key")
    monkeypatch.setattr(email.settings, "COMMERCIAL_RESEND_FROM_EMAIL", "commercial@example.com")

    response = Mock(status_code=200, text="{}", headers={})
    response.json.return_value = {"id": "synthetic-message"}
    post = Mock(return_value=response)
    monkeypatch.setattr(email.requests, "post", post)

    args = dict(lead_type="enterprise", name="Equipe Exemplo", email="lead@example.com",
                recipient="inbox@example.com")
    assert email.send_public_lead_email(**args, reference="qa-reference")["provider_message_id"] == "synthetic-message"
    commercial = post.call_args.kwargs
    assert commercial["headers"]["Authorization"] == "Bearer fixture-commercial-key"
    assert commercial["headers"]["Idempotency-Key"] == "sunbeat-commercial-qa-reference"
    assert commercial["json"]["from"] == "commercial@example.com"

    email.send_public_lead_email(**args)
    operations = post.call_args.kwargs
    assert operations["headers"]["Authorization"] == "Bearer fixture-operations-key"
    assert operations["json"]["from"] == "operations@example.com"

    monkeypatch.setattr(email.settings, "COMMERCIAL_RESEND_API_KEY", None)
    post.reset_mock()
    with pytest.raises(RuntimeError, match="Commercial Resend sender"):
        email.send_public_lead_email(**args, reference="another-qa-reference")
    post.assert_not_called()
