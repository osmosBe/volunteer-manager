import base64
import json
from email import policy
from email.parser import BytesParser

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config.settings import Settings
from app.database.session import get_db
from app.mail import service
from app.mail.providers import MicrosoftGraphMailProvider
from app.main import app
from app.models import OutboxMessage
from app.services.mail_delivery import (
    BATCH_LIMIT,
    MailDeliveryError,
    next_outbox_batch,
    outbox_transport,
    send_outbox_message,
    set_outbox_transport,
)
from tests.test_mail_delivery import add_message, build_mail_database
from tests.test_mail_layout import assert_alternatives, styled_snapshot


@pytest.fixture
def graph(monkeypatch):
    requests = []
    responses = []

    def respond(request):
        requests.append(request)
        outcome = responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome)

    class TestToken:
        def get_access_token(self):
            return "fictional-test-token"

    settings = Settings(
        mail_provider="graph",
        mail_from_address="outbox@example.org",
        m365_client_secret="unused-test-value",
        m365_client_id="local",
        m365_tenant_id="local",
    )
    monkeypatch.setattr(service, "get_settings", lambda: settings)
    monkeypatch.setattr(
        service, "ClientSecretGraphTokenProvider", lambda *args: TestToken()
    )
    service.get_outbox_graph_service.cache_clear()
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(
            service,
            "MicrosoftGraphMailProvider",
            lambda token, **kwargs: MicrosoftGraphMailProvider(
                token, client=http, **kwargs
            ),
        )
        yield requests, responses
    service.get_outbox_graph_service.cache_clear()


def test_choice_and_explicit_batch_with_disabled_smtp(tmp_path, graph):
    session_factory = build_mail_database(tmp_path)
    requests, responses = graph

    def override_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    try:
        with session_factory() as db:
            manual = add_message(db)
            rows = [
                OutboxMessage(
                    volunteer_id=manual.volunteer_id,
                    kind="test",
                    subject="Local fixture",
                    body="Fixture message",
                    delivery_mode=mode,
                )
                for mode in ["automatic", "automatic", "disabled"]
            ]
            db.add_all(rows)
            db.commit()
            first, second, disabled = [row.id for row in rows]
            manual_id = manual.id
            assert outbox_transport(db) == "smtp"
            assert next_outbox_batch(db) == [first, second]
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        changed = client.post("/admin/outbox/versandweg", data={"transport": "graph"})
        assert changed.status_code == 200
        assert 'value="graph" selected' in changed.text
        assert not requests
        batch = {
            "message_ids": [first, first, disabled, manual_id],
            "transport": "graph",
        }
        assert (
            client.post(
                "/admin/outbox/automatik", data={**batch, "transport": "smtp"}
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/admin/outbox/automatik",
                data={**batch, "message_ids": [first] * (BATCH_LIMIT + 1)},
            ).status_code
            == 422
        )
        responses.append(202)
        assert (
            "1 von 3 Nachrichten übergeben"
            in client.post("/admin/outbox/automatik", data=batch).text
        )
        assert (
            "0 von 3 Nachrichten übergeben"
            in client.post("/admin/outbox/automatik", data=batch).text
        )
        assert len(requests) == 1
        payload = json.loads(requests[0].content)["message"]
        assert (
            payload["toRecipients"][0]["emailAddress"]["address"]
            == "recipient@example.org"
        )
        assert payload["subject"] == "Local fixture"
        responses.append(202)
        assert (
            client.post(
                f"/admin/outbox/{manual_id}/senden", data={"transport": "graph"}
            ).status_code
            == 200
        )
        with session_factory() as db:
            assert next_outbox_batch(db) == [second]
            assert db.get(OutboxMessage, disabled).attempted_at is None
            assert db.get(OutboxMessage, first).attempted_via == "graph"
            assert db.get(OutboxMessage, manual_id).sent_at
        assert len(requests) == 2
    finally:
        app.dependency_overrides.pop(get_db)


@pytest.mark.parametrize("outcome", [httpx.ReadTimeout("local timeout"), 503])
def test_uncertain_graph_request_is_submitted_once(tmp_path, graph, outcome):
    requests, responses = graph
    responses.append(outcome)
    with build_mail_database(tmp_path)() as db:
        message = add_message(db)
        set_outbox_transport(db, "graph")
        db.commit()
        with pytest.raises(MailDeliveryError):
            send_outbox_message(db, message)
        assert message.sent_at is None
        assert message.attempted_at is not None
        assert message.last_error in {"network_timeout", "provider_unavailable"}
        with pytest.raises(MailDeliveryError):
            send_outbox_message(db, message)
        assert len(requests) == 1


def test_rejected_graph_delivery_can_be_retried_explicitly(tmp_path, graph):
    requests, responses = graph
    responses.extend([403, 202])
    with build_mail_database(tmp_path)() as db:
        message = add_message(db)
        message.delivery_mode = "automatic"
        set_outbox_transport(db, "graph")
        db.commit()
        with pytest.raises(MailDeliveryError):
            send_outbox_message(db, message)
        assert message.last_error == "authorization_failed"
        assert not next_outbox_batch(db)
        assert message.attempted_at is None
        send_outbox_message(db, message)
        assert message.sent_at
        assert len(requests) == 2


def test_invalid_queued_message_remains_visible_without_blocking_batch(tmp_path, graph):
    requests, _ = graph
    with build_mail_database(tmp_path)() as db:
        message = add_message(db)
        message.delivery_mode = "automatic"
        message.body = ""
        set_outbox_transport(db, "graph")
        db.commit()
        with pytest.raises(MailDeliveryError):
            send_outbox_message(db, message, automatic_only=True)
        assert message.last_error == "invalid_message"
        assert message.attempted_at is None
        assert not next_outbox_batch(db)
        assert not requests


def test_styled_graph_contains_original_text_and_html(tmp_path, graph):
    requests, responses = graph
    with build_mail_database(tmp_path)() as db:
        message = styled_snapshot(db)
        set_outbox_transport(db, "graph")
        responses.append(202)
        send_outbox_message(db, message)
        assert len(requests) == 1
        assert requests[0].headers["Content-Type"] == "text/plain"
        email = BytesParser(policy=policy.default).parsebytes(
            base64.b64decode(requests[0].content)
        )
        assert email["To"] == message.recipient_email
        assert_alternatives(email, message)


@pytest.mark.parametrize("styled", [False, True])
def test_blank_guardian_form_is_the_only_graph_attachment(tmp_path, graph, styled):
    from tests.test_guardian_consent import PDF

    requests, responses = graph
    with build_mail_database(tmp_path)() as db:
        message = add_message(db)
        message.kind = "guardian_consent"
        message.blank_guardian_form = PDF
        if styled:
            message.html_body = "<p>Einwilligung</p>"
        set_outbox_transport(db, "graph")
        db.commit()
        responses.append(202)
        send_outbox_message(db, message)
        if styled:
            mail = BytesParser(policy=policy.default).parsebytes(
                base64.b64decode(requests[0].content)
            )
            (attachment,) = mail.iter_attachments()
            assert attachment.get_content_type() == "application/pdf"
            assert attachment.get_payload(decode=True) == PDF
        else:
            (attachment,) = json.loads(requests[0].content)["message"]["attachments"]
            assert attachment["contentType"] == "application/pdf"
            assert base64.b64decode(attachment["contentBytes"]) == PDF
