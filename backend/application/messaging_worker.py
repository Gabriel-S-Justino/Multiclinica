import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import Engine, func, or_, select, text
from sqlalchemy.orm import Session, aliased

from backend.application.ai_boundary import Intent, SafeTurn, provider_menu_text
from backend.application.messaging_flow import Flow
from backend.application.messaging_intent import menu_intent
from backend.application.messaging_session import contact_session
from backend.application.webhooks import channel_for, credentials
from backend.config import Settings
from backend.domain.scheduling import SchedulingError
from backend.infrastructure.db import transaction
from backend.infrastructure.fields import seal, unseal
from backend.infrastructure.messaging_models import (
    Dispatch,
    InboundJob,
    MessagingChannel,
    MessagingSession,
)
from backend.infrastructure.models import AuditLog, Tenant
from backend.infrastructure.portal_models import IntegrationConfig, Message
from backend.infrastructure.scheduling_models import (
    Appointment,
    Contact,
    ContactPatientLink,
    ConversationState,
    OutboxEvent,
)
from backend.infrastructure.security import digest
from backend.infrastructure.whatsapp import CloudAPI, ProviderFailure, WhatsAppProvider

STATUS_MATCH_ATTEMPTS = 3


@dataclass
class MenuIntentRequest(Exception):
    job_id: UUID
    session_id: UUID
    state_version: int
    config_version: int
    text: str
    intent: Intent = Intent.UNKNOWN


def provider_channel(db: Session, channel_id: UUID) -> MessagingChannel:
    """Freeze delivery authorization without taking the clinic's scheduling lock."""
    channel = channel_for(db, channel_id)
    tenant = db.get(
        Tenant, channel.tenant_id, populate_existing=True, with_for_update={"read": True}
    )
    db.refresh(channel, with_for_update={"read": True})
    if not channel.active or not tenant or not tenant.active:
        raise HTTPException(404, "channel_unavailable")
    return channel


def locked_contact(db: Session, contact_id: UUID) -> Contact | None:
    active = db.scalar(
        text("SELECT public.lock_messaging_contact(:contact)"), {"contact": contact_id}
    )
    return db.get(Contact, contact_id, populate_existing=True) if active else None


def lock_channel(db: Session, channel_id: UUID) -> MessagingChannel:
    channel = channel_for(db, channel_id)
    db.execute(text("SELECT public.lock_schedule(:tenant)"), {"tenant": channel.tenant_id})
    db.refresh(channel)
    tenant = db.get(Tenant, channel.tenant_id, populate_existing=True)
    if not channel.active or not tenant or not tenant.active:
        raise HTTPException(404, "channel_unavailable")
    return channel


def now(db: Session) -> datetime:
    value = db.scalar(select(func.clock_timestamp()))
    if not isinstance(value, datetime):
        raise RuntimeError("clock_unavailable")
    return value


def session_for(
    db: Session,
    settings: Settings,
    channel: MessagingChannel,
    payload: dict[str, Any],
    moment: datetime,
) -> tuple[MessagingSession, ConversationState]:
    phone = payload["phone"]
    phone_hash = digest(settings, f"contact:{channel.tenant_id}", phone)
    contact = db.scalar(
        select(Contact).where(
            Contact.tenant_id == channel.tenant_id, Contact.phone_hash == phone_hash
        )
    )
    if not contact:
        row_id = uuid4()
        contact = Contact(
            id=row_id,
            tenant_id=channel.tenant_id,
            phone_hash=phone_hash,
            phone_ciphertext=seal(settings, channel.tenant_id, "contact", row_id, "phone", phone),
        )
        db.add(contact)
        db.flush()
    if not contact.active:
        raise SchedulingError("contact_unavailable")
    session = contact_session(db, settings, channel, contact, moment)
    state = db.scalar(
        select(ConversationState)
        .where(
            ConversationState.tenant_id == channel.tenant_id,
            ConversationState.conversation_id == session.conversation_id,
        )
        .with_for_update()
    )
    if not state:
        raise SchedulingError("conversation_conflict")
    return session, state


def callback(db: Session, channel: MessagingChannel, payload: dict[str, Any]) -> bool:
    match = Dispatch.provider_id == payload["id"]
    if payload.get("dispatch_id"):
        match = (Dispatch.id == UUID(payload["dispatch_id"])) & or_(
            match, Dispatch.provider_id.is_(None) & Dispatch.status.in_(("sending", "unknown"))
        )
    row = db.scalar(
        select(Dispatch)
        .join(MessagingSession, MessagingSession.id == Dispatch.session_id)
        .where(
            Dispatch.tenant_id == channel.tenant_id,
            MessagingSession.channel_id == channel.id,
            match,
        )
        .with_for_update()
    )
    if not row:
        return False
    if row.provider_id is None:
        row.provider_id = payload["id"]
    rank = {
        "pending": 0,
        "sending": 0,
        "unknown": 0,
        "sent": 1,
        "failed": 1,
        "delivered": 2,
        "read": 3,
    }
    target = payload["status"]
    if rank.get(target, 0) > rank.get(row.status, 0) or (
        target == "failed" and row.status == "sent"
    ):
        row.status = target
        message = db.get(Message, row.message_id)
        if message:
            message.delivery_status = target
    return True


def process_one(engine: Engine, settings: Settings, channel_id: UUID) -> bool:
    try:
        return _process_one(engine, settings, channel_id)
    except MenuIntentRequest as request:
        # The first transaction rolled back. No schedule lock or partially saved
        # flow crosses provider I/O. Configuration and consent stay locked here.
        with transaction(engine) as db:
            channel = provider_channel(db, channel_id)
            session = db.get(MessagingSession, request.session_id, with_for_update={"read": True})
            state = (
                db.scalar(
                    select(ConversationState)
                    .where(ConversationState.conversation_id == session.conversation_id)
                    .with_for_update(read=True)
                )
                if session
                else None
            )
            contact = locked_contact(db, session.contact_id) if session else None
            if (
                session
                and not session.opted_out
                and contact
                and contact.active
                and state
                and state.version == request.state_version
                and state.state == "MENU"
            ):
                request.intent = menu_intent(
                    db,
                    engine,
                    settings,
                    channel.tenant_id,
                    session.id,
                    str(request.job_id),
                    request.text,
                    expected_version=request.config_version,
                )
        return _process_one(engine, settings, channel_id, request)


def _process_one(
    engine: Engine, settings: Settings, channel_id: UUID, prepared: MenuIntentRequest | None = None
) -> bool:
    with transaction(engine) as db:
        channel = lock_channel(db, channel_id)
        moment = now(db)
        older = aliased(InboundJob)
        earlier_in_conversation = (
            select(older.id)
            .where(
                older.channel_id == channel.id,
                older.tenant_id == channel.tenant_id,
                older.status == "pending",
                older.kind == "message",
                older.sequence < InboundJob.sequence,
                or_(
                    older.sender_key == InboundJob.sender_key,
                    older.sender_key.is_(None),
                    InboundJob.sender_key.is_(None),
                ),
            )
            .exists()
        )
        job = db.scalar(
            select(InboundJob)
            .where(
                InboundJob.channel_id == channel.id,
                InboundJob.tenant_id == channel.tenant_id,
                InboundJob.status == "pending",
                InboundJob.available_at <= moment,
                or_(InboundJob.kind.in_(("status", "consent")), ~earlier_in_conversation),
            )
            .order_by((InboundJob.kind == "consent").desc(), InboundJob.sequence)
            .limit(1)
            .with_for_update()
        )
        if job is None:
            return False
        job.attempts += 1
        try:
            with db.begin_nested():
                payload = json.loads(
                    unseal(
                        settings,
                        channel.tenant_id,
                        "inbound",
                        job.id,
                        "payload",
                        job.payload_ciphertext,
                    )
                )
                if job.kind == "status":
                    if not callback(db, channel, payload):
                        if job.attempts < STATUS_MATCH_ATTEMPTS:
                            # O status pode chegar antes de gravarmos o retorno do envio.
                            raise SchedulingError("status_unmatched")
                        # Sem mensagem correspondente (ex.: enviada pelo app da Meta):
                        # encerra sem bloquear nada.
                        job.status, job.error_code = "done", "status_unmatched"
                        return True
                else:
                    provider_at = datetime.fromtimestamp(payload["timestamp"], UTC)
                    if provider_at > moment + timedelta(minutes=5):
                        raise SchedulingError("invalid_timestamp")
                    session, state = session_for(db, settings, channel, payload, provider_at)
                    message_id = uuid4()
                    db.add(
                        Message(
                            id=message_id,
                            tenant_id=channel.tenant_id,
                            conversation_id=session.conversation_id,
                            body_ciphertext=seal(
                                settings,
                                channel.tenant_id,
                                "message",
                                message_id,
                                "body",
                                payload["text"]
                                if payload["type"] == "text"
                                else "[Tipo de mensagem não suportado]",
                            ),
                            direction="inbound",
                            delivery_status="received",
                            created_at=provider_at,
                        )
                    )
                    session.last_inbound_at = max(
                        session.last_inbound_at or provider_at, provider_at
                    )
                    flow = Flow(db, settings, channel, session, state, moment, str(job.id))
                    command = (
                        payload["text"].strip().casefold() if payload["type"] == "text" else ""
                    )
                    if command in {"parar", "retomar"}:
                        previous = session.consent_at
                        if (
                            previous is None
                            or provider_at > previous
                            or (
                                provider_at == previous
                                and command == "parar"
                                and not session.opted_out
                            )
                        ):
                            # Stale ordinary messages do not supersede an explicit consent decision.
                            session.consent_at = provider_at
                            if session.opted_out != (command == "parar"):
                                flow.handle(command, "text")
                        session.last_provider_at = max(
                            session.last_provider_at or provider_at, provider_at
                        )
                    elif session.last_provider_at and provider_at < session.last_provider_at:
                        if state.state != "HUMAN_HANDOFF" and not session.opted_out:
                            flow.say(
                                "Recebemos uma mensagem anterior. Reconfirme a opção mais recente ou envie menu."
                            )
                    else:

                        def classify(message: str) -> Intent:
                            safe = provider_menu_text(SafeTurn(message, "MENU", frozenset(Intent)))
                            config = db.scalar(
                                select(IntegrationConfig).where(
                                    IntegrationConfig.tenant_id == channel.tenant_id,
                                    IntegrationConfig.provider == "ai",
                                )
                            )
                            if (
                                safe is None
                                or config is None
                                or config.verified_version != config.version
                            ):
                                return Intent.UNKNOWN
                            if prepared is None:
                                raise MenuIntentRequest(
                                    job.id, session.id, state.version, config.version, safe
                                )
                            if (
                                prepared.job_id == job.id
                                and prepared.session_id == session.id
                                and prepared.state_version == state.version
                                and prepared.config_version == config.version
                            ):
                                return prepared.intent
                            return Intent.UNKNOWN

                        try:
                            with db.begin_nested():
                                flow.handle(
                                    payload["text"],
                                    payload["type"],
                                    classify,
                                )
                                db.flush()
                        except (SchedulingError, ValidationError, ValueError):
                            db.expire_all()
                            flow = Flow(db, settings, channel, session, state, moment, str(job.id))
                            flow.say(
                                "Não foi possível concluir essa etapa. O agendamento não foi alterado. Envie menu para recomeçar ou humano para atendimento."
                            )
                        session.last_provider_at = provider_at
                    flow.save()
                job.status, job.error_code, job.processed_at = "done", None, now(db)
        except MenuIntentRequest:
            raise
        except SchedulingError as error:
            job.error_code = error.code
            job.available_at = moment + timedelta(
                seconds=min(300, 2**job.attempts) + secrets.randbelow(3)
            )
            if job.attempts >= 8 or error.code == "invalid_timestamp":
                job.status = "dead"
        except Exception:
            # Driver/provider strings may include sensitive values; never persist them.
            job.error_code = "processing_failed"
            job.available_at = moment + timedelta(seconds=min(300, 2**job.attempts))
            if job.attempts >= 8:
                job.status = "dead"
        return True


def bridge_replies(db: Session, channel: MessagingChannel, moment: datetime) -> None:
    rows = list(
        db.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.tenant_id == channel.tenant_id,
                OutboxEvent.event_type == "message.send",
                OutboxEvent.status == "pending",
            )
            .order_by(OutboxEvent.created_at)
            .limit(50)
            .with_for_update()
        )
    )
    for event in rows:
        message = db.get(Message, event.aggregate_id)
        if not message:
            event.status = "dead"
            continue
        session = db.scalar(
            select(MessagingSession).where(
                MessagingSession.tenant_id == channel.tenant_id,
                MessagingSession.channel_id == channel.id,
                MessagingSession.conversation_id == message.conversation_id,
            )
        )
        if not session:
            # Sem conversa iniciada pelo contato no WhatsApp não há janela de envio; a
            # resposta fica registrada como bloqueada em vez de esperar para sempre.
            message.delivery_status = "blocked"
            event.status = "done"
            continue
        if not db.scalar(
            select(Dispatch.id).where(
                Dispatch.tenant_id == channel.tenant_id, Dispatch.message_id == message.id
            )
        ):
            db.add(
                Dispatch(
                    tenant_id=channel.tenant_id,
                    message_id=message.id,
                    session_id=session.id,
                    available_at=moment,
                )
            )
        event.status = "done"


def send_one(
    engine: Engine, settings: Settings, channel_id: UUID, provider: WhatsAppProvider | None = None
) -> bool:
    with transaction(engine) as db:
        channel = lock_channel(db, channel_id)
        moment = now(db)
        bridge_replies(db, channel, moment)
        expired = list(
            db.scalars(
                select(Dispatch)
                .join(MessagingSession, MessagingSession.id == Dispatch.session_id)
                .where(
                    Dispatch.tenant_id == channel.tenant_id,
                    MessagingSession.channel_id == channel.id,
                    Dispatch.status == "sending",
                    Dispatch.lease_until <= moment,
                )
            )
        )
        for expired_row in expired:
            expired_row.status, expired_row.error_code = "unknown", "lease_expired"
            message = db.get(Message, expired_row.message_id)
            if message:
                message.delivery_status = "unknown"
        row = db.scalar(
            select(Dispatch)
            .join(MessagingSession, MessagingSession.id == Dispatch.session_id)
            .where(
                Dispatch.tenant_id == channel.tenant_id,
                MessagingSession.channel_id == channel.id,
                Dispatch.status == "pending",
                Dispatch.available_at <= moment,
            )
            .order_by(Dispatch.available_at, Dispatch.id)
            .limit(1)
            .with_for_update()
        )
        if not row:
            return False
        if not channel.send_enabled:
            return False
        dispatch_id = row.id
        row.status, row.lease_until = "sending", moment + timedelta(seconds=60)

    with transaction(engine) as db:
        channel = provider_channel(db, channel_id)
        moment = now(db)
        claimed = db.get(Dispatch, dispatch_id, with_for_update=True)
        if not claimed or claimed.status != "sending":
            return True
        row = claimed
        if row.lease_until is None or moment >= row.lease_until:
            row.status, row.error_code = "unknown", "lease_expired"
            message = db.get(Message, row.message_id)
            if message:
                message.delivery_status = "unknown"
            return True
        if not channel.send_enabled:
            row.status, row.lease_until = "pending", None
            return False
        session = db.get(MessagingSession, row.session_id, with_for_update={"read": True})
        message = db.get(Message, row.message_id, with_for_update={"read": True})
        if not session or not message:
            row.status, row.error_code = "dead", "message_unavailable"
            return True
        contact = locked_contact(db, session.contact_id)
        in_window = bool(
            session.last_inbound_at and moment < session.last_inbound_at + timedelta(hours=24)
        )
        template = None
        if message.rescheduled_appointment_id:
            appointment = db.get_one(
                Appointment, message.rescheduled_appointment_id, with_for_update={"read": True}
            )
            verified = db.scalar(
                select(ContactPatientLink.id)
                .where(
                    ContactPatientLink.tenant_id == channel.tenant_id,
                    ContactPatientLink.contact_id == session.contact_id,
                    ContactPatientLink.patient_id == appointment.patient_id,
                    ContactPatientLink.revoked.is_(False),
                    ContactPatientLink.verification_method == "manual_clinic",
                    ContactPatientLink.verified_by.is_not(None),
                    ContactPatientLink.verified_at <= moment,
                    ContactPatientLink.verified_until > moment,
                )
                .with_for_update(read=True)
            )
            if (
                not verified
                or appointment.contact_id != session.contact_id
                or appointment.status not in {"scheduled", "confirmed"}
                or appointment.starts_at <= moment
            ):
                row.status, row.error_code, message.delivery_status = (
                    "blocked",
                    "notice_obsolete",
                    "blocked",
                )
                return True
            if not in_window and message.template_ciphertext:
                template = json.loads(
                    unseal(
                        settings,
                        channel.tenant_id,
                        "message",
                        message.id,
                        "template",
                        message.template_ciphertext,
                    )
                )
        if (
            not contact
            or not contact.active
            or session.opted_out != row.consent_ack
            or (not in_window and template is None)
        ):
            row.status, row.error_code, message.delivery_status = (
                "blocked",
                "window_or_consent",
                "blocked",
            )
            return True
        if provider is None:
            if not channel.graph_version:
                row.status, row.error_code = "dead", "provider_configuration"
                message.delivery_status = "dead"
                return True
            provider = CloudAPI(
                channel.phone_number_id,
                channel.graph_version,
                credentials(db, settings, channel, lock=True)["access_token"],
                callback_id=str(row.id),
            )
        destination = unseal(
            settings, channel.tenant_id, "contact", contact.id, "phone", contact.phone_ciphertext
        )
        content = unseal(
            settings, channel.tenant_id, "message", message.id, "body", message.body_ciphertext
        )
        tenant_id, actor_id = channel.tenant_id, channel.actor_user_id
        result, failure = None, None
        # Shared row locks preserve pause, consent and notice checks during I/O.
        # Unrelated appointments can acquire the clinic schedule lock meanwhile.
        config = db.scalar(
            select(IntegrationConfig)
            .where(
                IntegrationConfig.tenant_id == channel.tenant_id,
                IntegrationConfig.provider == "whatsapp",
            )
            .with_for_update(read=True)
        )
        row.config_version = config.version if config else None
        row.attempted_at = now(db)
        try:
            result = (
                provider.send_text(destination, content)
                if template is None
                else provider.send_reschedule(destination, template)
            )
        except ProviderFailure as error:
            failure = error
        except Exception:
            failure = ProviderFailure("delivery_unknown", ambiguous=True)
        row.attempts += 1
        row.lease_until = None
        if failure:
            row.error_code = failure.code
            row.status = (
                "unknown"
                if failure.ambiguous
                else "pending"
                if failure.retryable and row.attempts < 5
                else "dead"
            )
            row.available_at = now(db) + timedelta(
                seconds=max(failure.retry_after, min(300, 2**row.attempts) + secrets.randbelow(5))
            )
        else:
            row.provider_id, row.status, row.error_code = result, "sent", None
        if message:
            message.delivery_status = row.status
        db.add(
            AuditLog(
                tenant_id=tenant_id,
                actor_id=actor_id,
                action=f"message.{row.status}",
                resource_id=row.message_id,
                created_at=now(db),
            )
        )
    return True
