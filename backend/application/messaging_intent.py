import json
from uuid import UUID

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from backend.application import ai_quota
from backend.application.ai_boundary import (
    AIConfig,
    Intent,
    SafeTurn,
    interpret_safely,
    provider_menu_text,
)
from backend.config import Settings
from backend.infrastructure.chat_intent import ChatIntent
from backend.infrastructure.db import transaction
from backend.infrastructure.fields import unseal
from backend.infrastructure.portal_models import IntegrationConfig

ALLOWED_INTENTS = frozenset(Intent)
RESERVED_TOKENS = 4096


def menu_intent(
    db: Session,
    engine: Engine,
    settings: Settings,
    tenant_id: UUID,
    session_id: UUID,
    event_key: str,
    message: str,
    *,
    expected_version: int | None = None,
) -> Intent:
    safe_text = provider_menu_text(SafeTurn(message, "MENU", ALLOWED_INTENTS))
    if safe_text is None:
        return Intent.UNKNOWN
    turn = SafeTurn(safe_text, "MENU", ALLOWED_INTENTS)
    # Keep revocation ordered with the provider call, without a schedule lock.
    row = db.scalar(
        select(IntegrationConfig)
        .where(
            IntegrationConfig.tenant_id == tenant_id,
            IntegrationConfig.provider == "ai",
        )
        .with_for_update(read=True)
    )
    # Never send patient text with credentials that have not passed verification.
    if (
        row is None
        or row.verified_version != row.version
        or (expected_version is not None and row.version != expected_version)
    ):
        return Intent.UNKNOWN
    try:
        values = json.loads(
            unseal(
                settings,
                tenant_id,
                "integration",
                row.id,
                "ai",
                row.credentials_ciphertext,
            )
        )
        if values.get("enabled") != "true":
            return Intent.UNKNOWN
        endpoint = settings.ai_endpoints.get(values["provider"])
        if not endpoint or any(
            values.get(field) != endpoint for field in ("credential_endpoint", "approved_endpoint")
        ):
            return Intent.UNKNOWN
        model = values["model"]
        config = AIConfig(
            enabled=True,
            provider=values["provider"],
            model=model,
            data_policy_reference=values["data_policy_reference"],
            contract_reference=values["contract_reference"],
        )
        config.validate()
        provider = ChatIntent(
            model,
            values["api_key"],
            endpoint,
            openai=values["provider"] == "openai",
        )
        with transaction(engine) as usage:
            reservation = ai_quota.reserve(
                usage,
                tenant_id,
                event_key,
                str(session_id),
                provider=values["provider"],
                model=model,
                tokens=RESERVED_TOKENS,
                monthly_limit=int(values["monthly_tokens"]),
                conversation_limit=int(values["conversation_tokens"]),
                config_version=row.version,
            )
        if reservation is None:
            return Intent.UNKNOWN
        result = interpret_safely(provider, config, turn, quota_reserved=True)
        with transaction(engine) as usage:
            ai_quota.settle(
                usage,
                tenant_id,
                reservation,
                provider.used_tokens,
                succeeded=result.intent != Intent.UNKNOWN,
                provider_error=provider.failure_code,
            )
        return result.intent
    except Exception:
        # Storage and provider failures fall back to the menu without exposing text or credentials.
        return Intent.UNKNOWN
