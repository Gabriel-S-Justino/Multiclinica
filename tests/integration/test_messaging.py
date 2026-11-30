import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.application import ai_quota
from backend.application.messaging_worker import process_one, send_one
from backend.application.scheduling import Scheduler
from backend.application.scheduling_commands import HoldRequest, ReleaseRequest, RescheduleRequest
from backend.domain.permissions import ContactPrincipal, Principal
from backend.domain.scheduling import SchedulingError
from backend.infrastructure.fields import seal, unseal
from backend.infrastructure.messaging_models import (
    AIUsage,
    Dispatch,
    InboundJob,
    MessagingChannel,
    MessagingSession,
)
from backend.infrastructure.models import Membership, Unit, User
from backend.infrastructure.portal_models import IntegrationConfig, Message, ServiceQueue
from backend.infrastructure.scheduling_models import (
    Appointment,
    ContactPatientLink,
    ConversationState,
)
from backend.infrastructure.whatsapp import ProviderFailure
from backend.messaging_cli import active_channels, set_delivery
from tests.integration.test_scheduling import scheduling  # noqa: F401


class MessagingHarness:
    def __init__(self, h, client, channel_id, secret):
        self.h, self.client, self.channel_id, self.secret = h, client, channel_id, secret

    def envelope(self, content="oi", *, event_id=None, timestamp=None, kind="text"):
        return {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "200",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"phone_number_id": "100"},
                                "messages": [
                                    {
                                        "id": event_id or str(uuid4()),
                                        "from": "15550000000",
                                        "timestamp": str(
                                            timestamp or int(datetime.now(UTC).timestamp())
                                        ),
                                        "type": kind,
                                        "text": {"body": content},
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        }

    def post(self, payload, *, signature=None):
        raw = json.dumps(payload).encode()
        header = (
            signature
            if signature is not None
            else "sha256=" + hmac.new(self.secret.encode(), raw, hashlib.sha256).hexdigest()
        )
        return self.client.post(
            f"/v1/webhooks/whatsapp/{self.channel_id}",
            content=raw,
            headers={"X-Hub-Signature-256": header, "Content-Type": "application/json"},
        )

    def step(self, text, **kwargs):
        response = self.post(self.envelope(text, **kwargs))
        assert response.status_code == 200, response.text
        assert process_one(self.h.runtime, self.h.settings, self.channel_id)
        with Session(self.h.admin) as db:
            jobs = list(db.scalars(select(InboundJob).order_by(InboundJob.sequence)))
            assert jobs[-1].status == "done", jobs[-1].error_code
        return self.context()

    def context(self):
        with Session(self.h.admin) as db:
            session = db.scalar(
                select(MessagingSession).where(MessagingSession.channel_id == self.channel_id)
            )
            state = db.scalar(
                select(ConversationState).where(
                    ConversationState.conversation_id == session.conversation_id
                )
            )
            context = json.loads(
                unseal(
                    self.h.settings,
                    session.tenant_id,
                    "messaging_session",
                    session.id,
                    "context",
                    session.context_ciphertext,
                )
            )
            return state.state, context

    def option(self, **wanted):
        _, context = self.context()
        return next(
            key
            for key, value in context["options"].items()
            if all(value.get(field) == expected for field, expected in wanted.items())
        )

    def any_option(self):
        return next(iter(self.context()[1]["options"]))

    def book_to_review(self):
        self.step("menu")
        self.step(self.option(action="book"))
        self.step(self.option(service_id=str(self.h.ids["service"])))
        self.step(self.option(unit_id=str(self.h.ids["unit"])))
        self.step(self.option(professional_id=str(self.h.ids["professional"])))
        self.step(self.any_option())
        self.step(self.any_option())
        self.step(self.option(purpose=True))
        self.step("Paciente de teste WhatsApp")
        assert self.context()[0] == "REVIEW"


@pytest.fixture
def messaging(foundation, request, synthetic_password_hash):
    h = request.getfixturevalue("scheduling")
    client = foundation[-1]
    actor, member, channel_id, queue_id, integration_id = [uuid4() for _ in range(5)]
    secret = uuid4().hex + uuid4().hex
    with Session(h.admin) as db, db.begin():
        db.add(
            User(
                id=actor,
                login=f"worker-{actor}@internal.invalid",
                password_hash=synthetic_password_hash,
                is_service=True,
                active=True,
            )
        )
        db.flush()
        db.add(
            Membership(
                id=member, tenant_id=h.ids["tenant"], user_id=actor, role="messaging", active=True
            )
        )
        db.add(
            ServiceQueue(
                id=queue_id,
                tenant_id=h.ids["tenant"],
                name="Fila de teste",
                kind="general",
                active=True,
                hours=[],
                outside_hours_notice="Solicitação registrada para o próximo expediente.",
            )
        )
        db.flush()
        db.add(
            MessagingChannel(
                id=channel_id,
                tenant_id=h.ids["tenant"],
                phone_number_id="100",
                account_id="200",
                actor_user_id=actor,
                actor_membership_id=member,
                default_queue_id=queue_id,
                active=True,
                send_enabled=False,
            )
        )
        db.add(
            IntegrationConfig(
                id=integration_id,
                tenant_id=h.ids["tenant"],
                provider="whatsapp",
                credentials_ciphertext=seal(
                    h.settings,
                    h.ids["tenant"],
                    "integration",
                    integration_id,
                    "whatsapp",
                    json.dumps(
                        {"app_secret": secret, "verify_token": secret, "access_token": secret}
                    ),
                ),
                version=1,
                updated_at=datetime.now(UTC),
            )
        )
    return MessagingHarness(h, client, channel_id, secret)


def test_webhook_auth_before_parse_routing_and_persistent_dedup(messaging):
    p = messaging
    assert p.post({"bad": "payload"}, signature="sha256=invalid").status_code == 401
    assert p.post({"bad": "payload"}).status_code == 400
    envelope = p.envelope()
    for _ in range(3):
        assert p.post(envelope).status_code == 200
    # Eventos de outra conta são ignorados sem derrubar o lote (a Meta não reenvia).
    envelope["entry"][0]["id"] = "foreign"
    envelope["entry"][0]["changes"][0]["value"]["messages"][0]["id"] = str(uuid4())
    assert p.post(envelope).status_code == 200
    # Estados novos de entrega também não derrubam o lote.
    status = p.envelope()
    status["entry"][0]["changes"][0]["value"]["messages"] = []
    status["entry"][0]["changes"][0]["value"]["statuses"] = [{"id": "x", "status": "deleted"}]
    assert p.post(status).status_code == 200
    # Assinatura com caracteres fora de ASCII é recusada sem erro interno.
    odd = p.client.post(
        f"/v1/webhooks/whatsapp/{p.channel_id}",
        content=json.dumps(p.envelope()).encode(),
        headers={"X-Hub-Signature-256": "sha256=\xe7".encode("latin-1")},
    )
    assert odd.status_code == 401
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(InboundJob)) == 1
        assert db.get(MessagingChannel, p.channel_id).last_event_at is not None
    url = f"/v1/webhooks/whatsapp/{p.channel_id}"
    assert (
        p.client.get(
            url,
            params={"hub.mode": "subscribe", "hub.verify_token": p.secret, "hub.challenge": "123"},
        ).text
        == "123"
    )
    assert (
        p.client.get(
            url, params={"hub.mode": "subscribe", "hub.verify_token": "bad", "hub.challenge": "123"}
        ).status_code
        == 403
    )


@pytest.mark.parametrize("provider", ["openai", "gemini"])
@pytest.mark.parametrize("invalidate_result", [None, "config", "conversation"])
def test_configured_ai_routes_only_menu_and_preserves_fallback(
    messaging, monkeypatch, provider, invalidate_result
):
    p = messaging
    calls = []
    original_send = httpx.AsyncClient.send

    async def fake_send(self, request, **kwargs):
        url = str(request.url)
        if url != p.h.settings.ai_endpoints[provider] + "/chat/completions":
            return await original_send(self, request, **kwargs)
        body = json.loads(request.content)
        calls.append(body)
        # A different appointment can acquire the schedule lock during I/O.
        # Revocation is ordered by the configuration row lock instead.
        with Session(p.h.runtime) as observer, observer.begin():
            from backend.infrastructure.db import set_tenant

            set_tenant(observer, p.h.ids["tenant"])
            assert (
                observer.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"),
                    {"scope": f"clinic-schedule:{p.h.ids['tenant']}"},
                )
                is True
            )
            observer.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(OperationalError, match="lock timeout"):
                observer.execute(
                    select(IntegrationConfig)
                    .where(
                        IntegrationConfig.id == integration_id,
                    )
                    .with_for_update()
                )
        if provider == "openai":
            assert body["store"] is False
        else:
            assert body["max_tokens"] == 128
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "usage": {"total_tokens": 5000},
                "choices": [
                    {
                        "message": {
                            "content": '{"intent":"book","confidence":0.95,"needs_clarification":false}'
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    integration_id = uuid4()
    tenant_id = p.h.ids["tenant"]
    with Session(p.h.admin) as db, db.begin():
        db.add(
            IntegrationConfig(
                id=integration_id,
                tenant_id=tenant_id,
                provider="ai",
                version=1,
                updated_at=datetime.now(UTC),
                credentials_ciphertext=seal(
                    p.h.settings,
                    tenant_id,
                    "integration",
                    integration_id,
                    "ai",
                    json.dumps(
                        {
                            "enabled": "true",
                            "provider": provider,
                            "credential_endpoint": p.h.settings.ai_endpoints[provider],
                            "approved_endpoint": p.h.settings.ai_endpoints[provider],
                            "model": "synthetic",
                            "api_key": uuid4().hex,
                            "data_policy_reference": "TEST",
                            "contract_reference": "TEST",
                            "monthly_tokens": "4096",
                            "conversation_tokens": "4096",
                        }
                    ),
                ),
            )
        )
    p.step("menu")
    assert p.step("tenho dor")[0] == "MENU"
    assert p.step("quero marcar um horário")[0] == "MENU"
    assert not calls
    with Session(p.h.admin) as db, db.begin():
        db.get(IntegrationConfig, integration_id).verified_version = 1
    assert p.step("quero marcar com Mariana")[0] == "MENU"
    assert not calls
    from backend.application import messaging_worker

    apply_result = messaging_worker._process_one

    def process_after_change(engine, settings, channel_id, prepared=None):
        if prepared is not None and invalidate_result:
            with Session(p.h.admin) as db, db.begin():
                if invalidate_result == "config":
                    db.get(IntegrationConfig, integration_id).version += 1
                else:
                    db.scalar(select(ConversationState)).version += 1
        return apply_result(engine, settings, channel_id, prepared)

    monkeypatch.setattr(messaging_worker, "_process_one", process_after_change)
    assert p.step("quero marcar um horário")[0] == ("MENU" if invalidate_result else "SERVICE")
    assert len(calls) == 1
    p.step("menu")
    assert p.step("quero marcar outro horário")[0] == "MENU"
    assert len(calls) == 1
    with Session(p.h.admin) as db:
        usage = db.scalar(select(AIUsage))
        assert (usage.provider, usage.status, usage.used_tokens) == (provider, "complete", 5000)
        assert not db.scalar(select(func.count()).select_from(Appointment))


def test_worker_discovers_channels_and_delivery_requires_matching_configuration(messaging):
    p = messaging
    assert active_channels(p.h.runtime) == [p.channel_id]
    with Session(p.h.admin) as db, db.begin():
        with pytest.raises(SystemExit, match="incompleta"):
            set_delivery(db, p.h.settings, p.channel_id, True)
        channel = db.get(MessagingChannel, p.channel_id)
        row = db.scalar(select(IntegrationConfig))
        values = {
            "access_token": p.secret,
            "app_secret": p.secret,
            "verify_token": p.secret,
            "phone_number_id": channel.phone_number_id,
            "account_id": channel.account_id,
            "queue_id": str(channel.default_queue_id),
            "graph_version": "v25.0",
        }
        row.credentials_ciphertext = seal(
            p.h.settings,
            channel.tenant_id,
            "integration",
            row.id,
            "whatsapp",
            json.dumps(values),
        )
        row.verified_version = row.version
        channel.webhook_verified_at = datetime.now(UTC)
        db.flush()
        set_delivery(db, p.h.settings, p.channel_id, True)
        assert channel.send_enabled and channel.graph_version == "v25.0"
        set_delivery(db, p.h.settings, p.channel_id, False)
        assert not channel.send_enabled


def test_whatsapp_real_domain_booking_and_duplicate_confirmation(messaging):
    p = messaging
    p.book_to_review()
    code = p.option(confirm=True)
    payload = p.envelope(code)
    for _ in range(2):
        assert p.post(payload).status_code == 200
    assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    assert not process_one(p.h.runtime, p.h.settings, p.channel_id)
    assert p.context()[0] == "DONE"
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(Appointment)) == 1
        assert "Paciente de teste WhatsApp" not in " ".join(
            db.scalars(select(Message.body_ciphertext))
        )
        assert db.scalar(select(ConversationState.context)) == {}


def test_old_option_and_out_of_order_message_cannot_book(messaging):
    p = messaging
    p.step("menu")
    old = p.option(action="book")
    p.step("menu")
    assert p.step(old)[0] == "MENU"
    assert (
        p.step(p.option(action="book"), timestamp=int(datetime.now(UTC).timestamp()) - 100)[0]
        == "MENU"
    )
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(Appointment)) == 0


def test_handoff_silence_media_and_opt_out(messaging):
    p = messaging
    p.step("oi", kind="image")
    p.step("humano")
    with Session(p.h.admin) as db:
        before = db.scalar(select(func.count()).select_from(Dispatch))
    p.step("menu")
    p.step("", kind="image")
    assert p.context()[0] == "HUMAN_HANDOFF"
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(Dispatch)) == before
    p.step("parar")
    with Session(p.h.admin) as db:
        assert db.scalar(select(MessagingSession.opted_out))


def test_contact_worker_identity_cannot_release_other_contacts_hold(messaging):
    p = messaging
    p.step("menu")
    hold = p.h.hold()
    with Session(p.h.admin) as db:
        channel = db.get(MessagingChannel, p.channel_id)
        identity = ContactPrincipal(
            user_id=channel.actor_user_id,
            tenant_id=channel.tenant_id,
            membership_id=channel.actor_membership_id,
            role="messaging",
            mfa_verified=False,
            channel_id=channel.id,
            contact_id=uuid4(),
        )
    with Session(p.h.runtime) as db, db.begin(), pytest.raises(SchedulingError):
        Scheduler(db, p.h.settings, identity).release_hold(
            ReleaseRequest(
                idempotency_key=uuid4().hex,
                hold_id=UUID(hold["hold_id"]),
                contact_id=p.h.ids["contact"],
            )
        )


class FakeProvider:
    def __init__(self, failure=None):
        self.calls = 0
        self.failure = failure

    def send_text(self, destination, text):
        self.calls += 1
        if self.failure:
            raise self.failure
        return f"wamid-{uuid4()}"


@pytest.mark.parametrize("mode", ["success", "ambiguous", "closed_window", "opted_out", "disabled"])
def test_outbox_window_consent_and_unknown_no_resend(messaging, mode):
    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db, db.begin():
        db.get(MessagingChannel, p.channel_id).send_enabled = mode != "disabled"
        session = db.scalar(select(MessagingSession))
        if mode == "closed_window":
            session.last_inbound_at = datetime.now(UTC) - timedelta(hours=25)
        if mode == "opted_out":
            session.opted_out = True
    provider = FakeProvider(
        ProviderFailure("delivery_unknown", ambiguous=True) if mode == "ambiguous" else None
    )
    send_one(p.h.runtime, p.h.settings, p.channel_id, provider)
    expected = (
        "sent"
        if mode == "success"
        else "unknown"
        if mode == "ambiguous"
        else "pending"
        if mode == "disabled"
        else "blocked"
    )
    with Session(p.h.admin) as db:
        assert db.scalar(select(Dispatch.status)) == expected
    send_one(p.h.runtime, p.h.settings, p.channel_id, provider)
    assert provider.calls == (1 if mode in {"success", "ambiguous"} else 0)


def test_send_keeps_consent_locked_without_holding_schedule_lock(messaging):
    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db, db.begin():
        db.get(MessagingChannel, p.channel_id).send_enabled = True

    class Inspect:
        def send_text(self, destination, body):
            with Session(p.h.admin) as observer, observer.begin():
                assert observer.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:scope, 0))"),
                    {"scope": f"clinic-schedule:{p.h.ids['tenant']}"},
                )
            for model in (MessagingSession, MessagingChannel, IntegrationConfig):
                with Session(p.h.admin) as observer, observer.begin():
                    observer.execute(text("SET LOCAL lock_timeout = '100ms'"))
                    with pytest.raises(OperationalError, match="lock timeout"):
                        observer.execute(select(model).with_for_update())
            return "wamid-lock-test"

    assert send_one(p.h.runtime, p.h.settings, p.channel_id, Inspect())
    with Session(p.h.admin) as db:
        delivery = db.scalar(select(Dispatch))
        assert delivery.status == "sent"
        assert delivery.config_version == 1 and delivery.attempted_at is not None


def test_contact_lock_is_tenant_scoped_without_granting_updates(messaging):
    from backend.application.messaging_worker import locked_contact
    from backend.infrastructure.db import set_tenant

    p = messaging
    with Session(p.h.runtime) as db, db.begin():
        set_tenant(db, p.h.ids["tenant"])
        assert locked_contact(db, p.h.ids["contact"]).active
        assert not db.scalar(text("SELECT has_table_privilege(current_user, 'contacts', 'UPDATE')"))
    with Session(p.h.runtime) as db, db.begin():
        set_tenant(db, p.h.ids["other_tenant"])
        assert locked_contact(db, p.h.ids["contact"]) is None


def test_credential_alert_tracks_version_and_latest_verification(messaging):
    from types import SimpleNamespace

    from backend.application.integrations import Integrations

    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db, db.begin():
        db.get(MessagingChannel, p.channel_id).send_enabled = True
    rejected = FakeProvider(ProviderFailure("provider_unauthorized"))
    assert send_one(p.h.runtime, p.h.settings, p.channel_id, rejected)

    def health():
        with Session(p.h.runtime) as db, db.begin():
            from backend.infrastructure.db import set_tenant

            set_tenant(db, p.h.ids["tenant"])
            service = Integrations(SimpleNamespace(db=db, tenant_id=p.h.ids["tenant"]))
            return service._health(db.get(MessagingChannel, p.channel_id), datetime.now(UTC))

    assert health()["credentials_rejected"]
    with Session(p.h.admin) as db, db.begin():
        config = db.scalar(
            select(IntegrationConfig).where(IntegrationConfig.provider == "whatsapp")
        )
        config.verified_version, config.verified_at = config.version, datetime.now(UTC)
    assert not health()["credentials_rejected"]
    assert health()["failed_deliveries"] == 1
    with Session(p.h.admin) as db, db.begin():
        dispatch = db.scalar(select(Dispatch))
        dispatch.attempted_at = datetime.now(UTC) + timedelta(seconds=1)
    assert health()["credentials_rejected"]
    with Session(p.h.admin) as db, db.begin():
        db.scalar(select(IntegrationConfig)).version += 1
    assert not health()["credentials_rejected"]


def test_parallel_ingest_and_process_has_one_effect(messaging):
    p = messaging
    payload = p.envelope()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: p.post(payload).status_code, range(10)))
    assert results == [200] * 10
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(lambda _: process_one(p.h.runtime, p.h.settings, p.channel_id), range(10))
        )
    assert sum(results) == 1
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(Dispatch)) == 1


@pytest.mark.parametrize("action", ["cancel", "reschedule"])
def test_verified_contact_manages_appointment_via_explicit_options(messaging, action):
    p = messaging
    p.book_to_review()
    p.step(p.option(confirm=True))
    with Session(p.h.admin) as db, db.begin():
        row = db.scalar(select(Appointment))
        link = db.scalar(
            select(ContactPatientLink).where(ContactPatientLink.patient_id == row.patient_id)
        )
        link.verification_method = "manual_clinic"
        link.verified_by = p.h.ids["admin"]
        link.verified_at = datetime.now(UTC) - timedelta(minutes=1)
        link.verified_until = datetime.now(UTC) + timedelta(hours=1)
    p.step("menu")
    p.step(p.option(action="manage"))
    assert p.context()[0] == "APPOINTMENT"
    p.step(p.any_option())
    p.step(p.option(action=action))
    if action == "reschedule":
        p.step(p.any_option())
        p.step(p.any_option())
        assert p.context()[0] == "REVIEW"
    p.step(p.option(confirm=True))
    assert p.context()[0] == "DONE"
    with Session(p.h.admin) as db:
        states = list(db.scalars(select(Appointment.status)))
        assert (
            states == ["canceled"]
            if action == "cancel"
            else sorted(states) == ["rescheduled", "scheduled"]
        )


def test_delivery_callbacks_do_not_regress_read_state(messaging):
    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db, db.begin():
        db.get(MessagingChannel, p.channel_id).send_enabled = True
    send_one(p.h.runtime, p.h.settings, p.channel_id, FakeProvider())
    with Session(p.h.admin) as db:
        provider_id = db.scalar(select(Dispatch.provider_id))
    for status in ["read", "delivered", "sent", "failed"]:
        payload = p.envelope()
        value = payload["entry"][0]["changes"][0]["value"]
        value.pop("messages")
        value["statuses"] = [{"id": provider_id, "status": status}]
        assert p.post(payload).status_code == 200
        assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    with Session(p.h.admin) as db:
        assert db.scalar(select(Dispatch.status)) == "read"


def test_manual_identity_is_required_without_enumeration(messaging):
    p = messaging
    p.step("menu")
    p.step(p.option(action="manage"))
    with Session(p.h.admin) as db:
        before = list(
            db.scalars(select(Message.body_ciphertext).where(Message.direction == "outbound"))
        )
        assert len(before) == 2
        assert not p.context()[1].get("appointment_id")


def test_inactivity_reconfirms_and_expired_hold_does_not_confirm(messaging):
    p = messaging
    p.book_to_review()
    with Session(p.h.admin) as db, db.begin():
        session = db.scalar(select(MessagingSession))
        session.last_processed_at = datetime.now(UTC) - timedelta(hours=1)
    p.step(p.option(confirm=True))
    assert p.context()[0] == "RESUME"
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(Appointment)) == 0


def test_webhook_load_sample_durable_ack(messaging, record_property):
    p = messaging

    def request(_):
        started = time.perf_counter()
        response = p.post(p.envelope())
        return response.status_code, (time.perf_counter() - started) * 1000

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(request, range(100)))
    assert all(status == 200 for status, _ in results)
    timings = sorted(duration for _, duration in results)
    record_property("webhook_local_requests", 100)
    record_property("webhook_local_workers", 10)
    record_property("webhook_local_p95_ms", round(timings[94], 2))
    record_property("webhook_local_max_ms", round(timings[-1], 2))
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(InboundJob)) == 100


def test_idempotency_receipt_is_bound_to_contact_before_replay(messaging):
    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db:
        channel = db.get(MessagingChannel, p.channel_id)
        identity = ContactPrincipal(
            user_id=channel.actor_user_id,
            tenant_id=channel.tenant_id,
            membership_id=channel.actor_membership_id,
            role="messaging",
            mfa_verified=False,
            channel_id=channel.id,
            contact_id=p.h.ids["contact"],
        )
    command = HoldRequest(
        idempotency_key=uuid4().hex,
        service_id=p.h.ids["service"],
        unit_id=p.h.ids["unit"],
        contact_id=p.h.ids["contact"],
        professional_id=p.h.ids["professional"],
        starts_at=p.h.start,
    )
    with Session(p.h.runtime) as db, db.begin():
        receipt = Scheduler(db, p.h.settings, identity).create_hold(command)
    from dataclasses import replace

    forged = replace(identity, contact_id=uuid4())
    with (
        Session(p.h.runtime) as db,
        db.begin(),
        pytest.raises(SchedulingError, match="identity_unverified"),
    ):
        Scheduler(db, p.h.settings, forged).create_hold(command)
    assert receipt["hold_id"]


def test_revoked_service_actor_cannot_read_patient_flow(messaging):
    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db, db.begin():
        channel = db.get(MessagingChannel, p.channel_id)
        db.get(User, channel.actor_user_id).active = False
        before = db.scalar(select(func.count()).select_from(Dispatch))
    assert p.post(p.envelope("menu")).status_code == 200
    assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(Dispatch)) == before
        job = db.scalar(select(InboundJob).order_by(InboundJob.sequence.desc()).limit(1))
        assert job.status == "pending" and job.error_code == "permission_denied"


def test_unit_menu_is_bounded_and_paginated(messaging):
    p = messaging
    with Session(p.h.admin) as db, db.begin():
        db.add_all(
            Unit(tenant_id=p.h.ids["tenant"], name=f"Unidade sintética {index}")
            for index in range(15)
        )
    p.step("menu")
    p.step(p.option(action="book"))
    p.step(p.option(service_id=str(p.h.ids["service"])))
    first = p.context()[1]["options"]
    assert len(first) == 9
    assert p.step(p.option(offset=8))[0] == "UNIT"
    assert len(p.context()[1]["options"]) == 8


def test_ai_quota_counts_attempts_and_limits_conversations_per_month(messaging):
    p = messaging
    tenant = p.h.ids["tenant"]

    def reserve(key):
        return ai_quota.reserve(
            db,
            tenant,
            key,
            "contato-sintetico",
            provider="openai",
            model="synthetic",
            tokens=4096,
            monthly_limit=100000,
            conversation_limit=8192,
        )

    with Session(p.h.runtime) as db, db.begin():
        first = reserve("request-0001")
        assert first is not None
        ai_quota.settle(db, tenant, first, 100, succeeded=True)
        # O consumo real é registrado, mas cada tentativa conta como uma interpretação.
        second = reserve("request-0002")
        assert second is not None
        ai_quota.settle(db, tenant, second, 0, succeeded=False)
        assert reserve("request-0003") is None


def test_unmatched_status_never_blocks_patient_messages(messaging):
    p = messaging
    status = p.envelope()
    value = status["entry"][0]["changes"][0]["value"]
    value["messages"] = []
    value["statuses"] = [{"id": "wamid.desconhecido", "status": "delivered"}]
    assert p.post(status).status_code == 200
    assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    # O status aguarda uma nova tentativa, mas a mensagem do paciente segue na frente.
    assert p.post(p.envelope("menu")).status_code == 200
    assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    with Session(p.h.admin) as db:
        jobs = {job.kind: job for job in db.scalars(select(InboundJob))}
        assert jobs["message"].status == "done"
        assert jobs["status"].status == "pending"
    for _ in range(2):
        with Session(p.h.admin) as db, db.begin():
            db.scalar(select(InboundJob).where(InboundJob.kind == "status")).available_at = (
                datetime.now(UTC) - timedelta(seconds=1)
            )
        assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    with Session(p.h.admin) as db:
        job = db.scalar(select(InboundJob).where(InboundJob.kind == "status"))
        assert (job.status, job.error_code) == ("done", "status_unmatched")


def test_worker_heartbeat_and_expired_credential_cleanup(messaging):
    from backend.application.maintenance import heartbeat, purge_expired
    from backend.infrastructure.messaging_models import WorkerHeartbeat

    p = messaging
    heartbeat(p.h.runtime)
    heartbeat(p.h.runtime)
    removed = purge_expired(p.h.runtime)
    assert set(removed) == {
        "portal_sessions",
        "mfa_challenges",
        "recovery_tokens",
        "rate_limit_buckets",
    }
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(WorkerHeartbeat)) == 1


@pytest.mark.parametrize(
    "mode", ["template", "text", "no_consent", "revoked", "superseded", "revoked_after_claim"]
)
def test_staff_reschedule_notice(messaging, mode, monkeypatch):
    from zoneinfo import ZoneInfo

    from backend.infrastructure.models import Professional
    from backend.infrastructure.scheduling_models import ContactPatientLink

    p, h = messaging, messaging.h
    original = UUID(h.confirm(h.hold())["appointment_id"])
    h.identity = Principal(
        h.ids["collaborator"], h.ids["tenant"], h.ids["collaborator_member"], "collaborator", True
    )
    starts = h.start + timedelta(minutes=15)
    hold = h.hold(starts_at=starts, reschedule_appointment_id=original, appointment_version=0)
    if mode == "text":
        p.step("menu")
    command = RescheduleRequest(
        idempotency_key=uuid4().hex,
        appointment_id=original,
        contact_id=h.ids["contact"],
        version=0,
        hold_id=UUID(hold["hold_id"]),
        whatsapp_notice_authorized=mode
        in {"template", "revoked", "superseded", "revoked_after_claim"},
    )
    result = h.run("reschedule", command)
    assert h.run("reschedule", command) == result
    with Session(h.admin) as db, db.begin():
        db.get(MessagingChannel, p.channel_id).send_enabled = True
        if mode == "revoked":
            db.scalar(select(ContactPatientLink)).revoked = True
        name = db.get(Professional, h.ids["professional"]).display_name
        msg = db.scalars(
            select(Message).where(
                Message.rescheduled_appointment_id == UUID(result["appointment_id"])
            )
        ).one()
        body = unseal(h.settings, msg.tenant_id, "message", msg.id, "body", msg.body_ciphertext)
        assert (
            name in body
            and starts.astimezone(ZoneInfo("America/Sao_Paulo")).strftime("%H:%M") in body
        )
        msg_id = msg.id

    if mode == "superseded":
        replacement = UUID(result["appointment_id"])
        next_hold = h.hold(
            starts_at=starts + timedelta(minutes=15),
            reschedule_appointment_id=replacement,
            appointment_version=0,
        )
        h.run(
            "reschedule",
            RescheduleRequest(
                idempotency_key=uuid4().hex,
                appointment_id=replacement,
                contact_id=h.ids["contact"],
                version=0,
                hold_id=UUID(next_hold["hold_id"]),
            ),
        )

    if mode == "revoked_after_claim":
        from backend.application import messaging_worker

        lock = messaging_worker.provider_channel

        def lock_with_concurrent_change(db, channel_id):
            with Session(h.admin) as admin, admin.begin():
                admin.scalar(select(ContactPatientLink)).revoked = True
            return lock(db, channel_id)

        monkeypatch.setattr(messaging_worker, "provider_channel", lock_with_concurrent_change)

    class Capture:
        def send_text(self, destination, text):
            assert mode == "text" and destination == "+15550000000"
            return uuid4().hex

        def send_reschedule(self, destination, parameters):
            local = starts.astimezone(ZoneInfo("America/Sao_Paulo"))
            assert mode == "template" and destination == "+15550000000"
            assert parameters == [name, local.strftime("%d/%m/%Y"), local.strftime("%H:%M")]
            return uuid4().hex

    for _ in range(5):
        if not send_one(h.runtime, h.settings, p.channel_id, Capture()):
            break
    with Session(h.admin) as db:
        assert db.get(Message, msg_id).delivery_status == (
            "sent" if mode in {"template", "text"} else "blocked"
        )


def test_pause_after_read_prevents_dispatch(messaging, monkeypatch):
    from backend.application import messaging_worker

    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db, db.begin():
        db.get(MessagingChannel, p.channel_id).send_enabled = True
    read_channel = messaging_worker.channel_for

    def read_then_pause(db, channel_id):
        old = read_channel(db, channel_id)
        with Session(p.h.admin) as admin, admin.begin():
            admin.execute(
                text("SELECT public.lock_schedule(:tenant)"), {"tenant": p.h.ids["tenant"]}
            )
            admin.get(MessagingChannel, channel_id).send_enabled = False
        return old

    monkeypatch.setattr(messaging_worker, "channel_for", read_then_pause)
    provider = FakeProvider()
    assert not send_one(p.h.runtime, p.h.settings, p.channel_id, provider)
    assert provider.calls == 0


def test_out_of_order_consent_blocks_messages_but_delivers_ack(messaging):
    p = messaging
    ts = int(datetime.now(UTC).timestamp())
    p.step("menu", timestamp=ts)
    p.step("parar", timestamp=ts - 1)
    with Session(p.h.admin) as db, db.begin():
        assert db.scalar(select(MessagingSession)).opted_out
        db.get(MessagingChannel, p.channel_id).send_enabled = True
    provider = FakeProvider()
    assert send_one(p.h.runtime, p.h.settings, p.channel_id, provider)
    assert send_one(p.h.runtime, p.h.settings, p.channel_id, provider)
    assert provider.calls == 1
    with Session(p.h.admin) as db:
        assert {row.consent_ack: row.status for row in db.scalars(select(Dispatch))} == {
            False: "blocked",
            True: "sent",
        }
    p.step("retomar", timestamp=ts + 1)
    p.step("parar", timestamp=ts)
    with Session(p.h.admin) as db:
        assert not db.scalar(select(MessagingSession)).opted_out


def test_mixed_signed_webhook_preserves_valid_message(messaging):
    p = messaging
    envelope = p.envelope()
    messages = envelope["entry"][0]["changes"][0]["value"]["messages"]
    messages.append({**messages[0], "id": "invalid-fixture", "from": ""})
    assert p.post(envelope).status_code == 200
    with Session(p.h.admin) as db:
        assert db.scalar(select(func.count()).select_from(InboundJob)) == 1
    assert process_one(p.h.runtime, p.h.settings, p.channel_id)


def test_delayed_job_only_blocks_its_own_contact(messaging):
    p = messaging
    assert p.post(p.envelope(event_id="blocked-first")).status_code == 200
    assert p.post(p.envelope(event_id="blocked-second")).status_code == 200
    other = p.envelope(event_id="other-contact")
    other["entry"][0]["changes"][0]["value"]["messages"][0]["from"] = "15550000001"
    assert p.post(other).status_code == 200
    with Session(p.h.admin) as db, db.begin():
        job = db.scalar(select(InboundJob).where(InboundJob.event_key == "message:blocked-first"))
        job.available_at = datetime.now(UTC) + timedelta(minutes=1)
    assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    with Session(p.h.admin) as db:
        assert {job.event_key: job.status for job in db.scalars(select(InboundJob))} == {
            "message:blocked-first": "pending",
            "message:blocked-second": "pending",
            "message:other-contact": "done",
        }


def test_callback_reconciles_missing_provider_id_without_resending(messaging):
    p = messaging
    p.step("menu")
    with Session(p.h.admin) as db, db.begin():
        db.get(MessagingChannel, p.channel_id).send_enabled = True
    provider = FakeProvider(ProviderFailure("delivery_unknown", ambiguous=True))
    assert send_one(p.h.runtime, p.h.settings, p.channel_id, provider)
    with Session(p.h.admin) as db:
        delivery = db.scalar(select(Dispatch))
        assert delivery.status == "unknown" and delivery.provider_id is None
        dispatch_id = str(delivery.id)
    payload = p.envelope()
    value = payload["entry"][0]["changes"][0]["value"]
    value.pop("messages")
    value["statuses"] = [
        {
            "id": "wamid-confirmed",
            "status": "delivered",
            "biz_opaque_callback_data": dispatch_id,
        }
    ]
    assert p.post(payload).status_code == 200
    assert process_one(p.h.runtime, p.h.settings, p.channel_id)
    with Session(p.h.admin) as db:
        delivery = db.scalar(select(Dispatch))
        assert (delivery.status, delivery.provider_id) == ("delivered", "wamid-confirmed")
    assert not send_one(p.h.runtime, p.h.settings, p.channel_id, provider)
    assert provider.calls == 1
