"""Atomic token reservations. No prompts or model outputs are retained."""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from backend.infrastructure.db import set_tenant
from backend.infrastructure.messaging_models import AIUsage


def reserve(
    db: Session,
    tenant_id: UUID,
    request_key: str,
    conversation_key: str,
    *,
    provider: str,
    model: str,
    tokens: int,
    monthly_limit: int,
    conversation_limit: int,
) -> UUID | None:
    if (
        not 1 <= tokens <= 32000
        or not 1 <= monthly_limit <= 1000000000
        or not tokens <= conversation_limit <= monthly_limit
        or not 8 <= len(request_key) <= 128
        or not 1 <= len(conversation_key) <= 64
        or not 1 <= len(provider) <= 80
        or not 1 <= len(model) <= 120
    ):
        raise ValueError("invalid_ai_quota")
    set_tenant(db, tenant_id)
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"ai-quota:{tenant_id}"},
    )
    moment = db.scalar(select(func.clock_timestamp()))
    if not isinstance(moment, datetime):
        raise RuntimeError("clock_unavailable")
    period = moment.strftime("%Y-%m")
    # Reconcile interrupted workers under the same tenant lock used for reservations.
    # Keep the request key, so a retry cannot issue the same provider call twice.
    db.execute(
        update(AIUsage)
        .where(
            AIUsage.tenant_id == tenant_id,
            AIUsage.status == "reserved",
            AIUsage.created_at < moment - timedelta(minutes=5),
        )
        .values(status="abandoned", used_tokens=0)
    )
    existing = db.scalar(
        select(AIUsage).where(AIUsage.tenant_id == tenant_id, AIUsage.request_key == request_key)
    )
    if existing:
        if (
            existing.conversation_key,
            existing.provider,
            existing.model,
            existing.reserved_tokens,
        ) != (conversation_key, provider, model, tokens):
            raise ValueError("quota_idempotency_conflict")
        # A reserved/complete request must never authorize a second provider call.
        return None
    # Every attempted interpretation consumes one reservation, regardless of actual
    # token use. Abandoned reservations are released, while their keys remain unique.
    charged = func.coalesce(func.sum(AIUsage.reserved_tokens), 0)
    total = (
        db.scalar(
            select(charged).where(
                AIUsage.tenant_id == tenant_id,
                AIUsage.period == period,
                AIUsage.status != "abandoned",
            )
        )
        or 0
    )
    # O limite por conversa vale por contato e por mês, não para sempre.
    conversation = (
        db.scalar(
            select(charged).where(
                AIUsage.tenant_id == tenant_id,
                AIUsage.conversation_key == conversation_key,
                AIUsage.period == period,
                AIUsage.status != "abandoned",
            )
        )
        or 0
    )
    if total + tokens > monthly_limit or conversation + tokens > conversation_limit:
        return None
    row_id = uuid4()
    db.add(
        AIUsage(
            id=row_id,
            tenant_id=tenant_id,
            request_key=request_key,
            conversation_key=conversation_key,
            period=period,
            provider=provider,
            model=model,
            reserved_tokens=tokens,
            used_tokens=0,
            status="reserved",
            created_at=moment,
        )
    )
    db.flush()
    return row_id


def settle(
    db: Session, tenant_id: UUID, reservation_id: UUID, used_tokens: int, *, succeeded: bool
) -> None:
    set_tenant(db, tenant_id)
    row = db.scalar(
        select(AIUsage)
        .where(AIUsage.tenant_id == tenant_id, AIUsage.id == reservation_id)
        .with_for_update()
    )
    if not row or not 0 <= used_tokens <= 2**63 - 1:
        raise ValueError("invalid_usage")
    target = "complete" if succeeded else "failed"
    if row.status != "reserved":
        if row.status != target or row.used_tokens != used_tokens:
            raise ValueError("usage_conflict")
        return
    row.used_tokens, row.status = used_tokens, target
