from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select, text

from backend.application import ai_quota
from backend.application.ai_boundary import AIConfig, Intent, IntentResult, SafeTurn
from backend.application.portal_access import PortalContext, PortalError
from backend.application.portal_commands import (
    ChannelProvisionDraft,
    DeliveryDraft,
    IntegrationDraft,
)
from backend.infrastructure.chat_intent import ChatIntent
from backend.infrastructure.fields import seal, unseal
from backend.infrastructure.http_deadline import request_json
from backend.infrastructure.messaging_models import (
    Dispatch,
    InboundJob,
    MessagingChannel,
    MessagingSession,
    WorkerHeartbeat,
)
from backend.infrastructure.portal_models import IntegrationConfig, ServiceQueue
from backend.infrastructure.security import PASSWORDS, token

# Non-secret integration settings are returned separately; secrets never leave the backend.
PROVIDER_FIELDS = {
    "whatsapp": {
        "access_token",
        "app_secret",
        "verify_token",
        "phone_number_id",
        "account_id",
        "graph_version",
        "queue_id",
    },
    "ai": {
        "api_key",
        "provider",
        "model",
        "enabled",
        "data_policy_reference",
        "contract_reference",
        "monthly_tokens",
        "conversation_tokens",
    },
}
AI_CREDENTIALS = {"api_key", "provider", "model"}
AI_APPROVAL = {"data_policy_reference", "contract_reference"}
AI_POLICY = AI_APPROVAL | {"monthly_tokens", "conversation_tokens"}
SECRET_FIELDS = {"access_token", "app_secret", "api_key"}
# O token de verificação do webhook é gerado pelo servidor e mostrado ao dono para ser
# colado na Meta; não dá acesso a nada além do aperto de mão do webhook.
METADATA_FIELDS = {
    "whatsapp": {"phone_number_id", "account_id", "graph_version", "queue_id", "verify_token"},
    "ai": {"provider", "model", "enabled", *AI_POLICY},
}
# Versão da Graph API usada quando a clínica não informa outra.
DEFAULT_GRAPH_VERSION = "v25.0"
WORKER_ONLINE_WINDOW = timedelta(minutes=2)
FAILURE_WINDOW = timedelta(days=7)


def appsecret_proof(access_token: str, app_secret: str) -> str:
    """Prova exigida pela Meta que confirma, numa só chamada, o token e o segredo do app."""
    return hmac.new(app_secret.encode(), access_token.encode(), hashlib.sha256).hexdigest()


class AIAuthenticationRejected(PortalError):
    """The rejection must commit before its 409 response is returned."""


class Integrations:
    def __init__(self, ctx: PortalContext) -> None:
        self.ctx, self.db = ctx, ctx.db

    def _config(self, provider: str) -> IntegrationConfig | None:
        return self.db.scalar(
            select(IntegrationConfig).where(
                IntegrationConfig.tenant_id == self.ctx.tenant_id,
                IntegrationConfig.provider == provider,
            )
        )

    def _values(self, row: IntegrationConfig | None, provider: str) -> dict[str, str]:
        if row is None:
            return {}
        result = json.loads(
            unseal(
                self.ctx.settings,
                self.ctx.tenant_id,
                "integration",
                row.id,
                provider,
                row.credentials_ciphertext,
            )
        )
        if not isinstance(result, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) for key, value in result.items()
        ):
            raise PortalError("invalid_integration_fields", 422)
        return result

    def _health(self, channel: MessagingChannel | None, moment: datetime) -> dict[str, Any]:
        seen = self.db.scalar(select(func.max(WorkerHeartbeat.seen_at)))
        failures: dict[str, int] = {}
        oldest = processed = None
        dead = 0
        credentials_rejected = False
        if channel is not None:
            jobs = (
                select(InboundJob)
                .where(
                    InboundJob.tenant_id == channel.tenant_id, InboundJob.channel_id == channel.id
                )
                .subquery()
            )
            oldest, processed, dead = self.db.execute(
                select(
                    func.min(func.coalesce(jobs.c.received_at, jobs.c.available_at)).filter(
                        jobs.c.status == "pending"
                    ),
                    func.max(jobs.c.processed_at).filter(jobs.c.kind.in_(("message", "consent"))),
                    func.count().filter(jobs.c.status == "dead"),
                )
            ).one()
            failures = {
                str(code): int(total)
                for code, total in self.db.execute(
                    select(Dispatch.error_code, func.count())
                    .join(MessagingSession, MessagingSession.id == Dispatch.session_id)
                    .where(
                        Dispatch.tenant_id == self.ctx.tenant_id,
                        MessagingSession.channel_id == channel.id,
                        Dispatch.status.in_(("dead", "unknown", "failed")),
                        Dispatch.available_at >= moment - FAILURE_WINDOW,
                    )
                    .group_by(Dispatch.error_code)
                ).tuples()
            }
            config = self._config("whatsapp")
            if config is not None:
                verified_at = (
                    config.verified_at if config.verified_version == config.version else None
                )
                credentials_rejected = bool(
                    self.db.scalar(
                        select(Dispatch.id)
                        .join(MessagingSession, MessagingSession.id == Dispatch.session_id)
                        .where(
                            Dispatch.tenant_id == self.ctx.tenant_id,
                            MessagingSession.channel_id == channel.id,
                            Dispatch.status.in_(("dead", "unknown", "failed")),
                            Dispatch.error_code == "provider_unauthorized",
                            Dispatch.config_version == config.version,
                            Dispatch.attempted_at
                            >= max(moment - FAILURE_WINDOW, verified_at or config.updated_at),
                        )
                        .limit(1)
                    )
                )
        return {
            "worker_online": bool(seen and moment - seen <= WORKER_ONLINE_WINDOW),
            "worker_seen_at": seen.isoformat() if seen else None,
            "last_event_at": channel.last_event_at.isoformat()
            if channel and channel.last_event_at
            else None,
            "webhook_verified_at": channel.webhook_verified_at.isoformat()
            if channel and channel.webhook_verified_at
            else None,
            "failed_deliveries": sum(failures.values()),
            "dead_inbound": dead,
            "oldest_pending_seconds": max(0, int((moment - oldest).total_seconds()))
            if oldest
            else None,
            "last_processed_at": processed.isoformat() if processed else None,
            "credentials_rejected": credentials_rejected,
        }

    def list(self) -> dict[str, Any]:
        moment = self.ctx.admin()
        channels = list(
            self.db.scalars(
                select(MessagingChannel).where(MessagingChannel.tenant_id == self.ctx.tenant_id)
            )
        )
        channel = channels[0] if channels else None
        rows = {
            row.provider: row
            for row in self.db.scalars(
                select(IntegrationConfig).where(IntegrationConfig.tenant_id == self.ctx.tenant_id)
            )
        }
        response: list[dict[str, Any]] = []
        for provider in PROVIDER_FIELDS:
            row = rows.get(provider)
            values = self._values(row, provider)
            required = AI_CREDENTIALS if provider == "ai" else PROVIDER_FIELDS[provider]
            complete = all(values.get(key) for key in required)
            verified = bool(row and row.verified_version == row.version)
            metadata = {key: values[key] for key in METADATA_FIELDS[provider] if key in values}
            if provider == "ai":
                endpoint = self.ctx.settings.ai_endpoints.get(values.get("provider", ""))
                bound = bool(endpoint and values.get("credential_endpoint") == endpoint)
                verified = verified and bound
                if row and values.get("api_key") and not bound:
                    metadata["endpoint_changed"] = "true"
                    if endpoint:
                        metadata["current_endpoint"] = endpoint
                if not bound or values.get("approved_endpoint") != endpoint:
                    for key in AI_APPROVAL:
                        metadata.pop(key, None)
                    metadata["enabled"] = "false"
                if row and bound and values.get("enabled") == "true":
                    incident = ai_quota.provider_incident(
                        self.db, self.ctx.tenant_id, row.version, moment
                    )
                    if incident:
                        metadata["provider_error"] = incident[0]
                        if incident[1]:
                            metadata["provider_retry_at"] = incident[1].isoformat()
            # Etapas na ordem em que o dono as conclui; cada uma informa se já está pronta.
            steps: list[tuple[str, bool]] = [("fill_credentials", complete)]
            steps.append(("verify_credentials", verified))
            if provider == "whatsapp":
                mismatch = bool(
                    channel
                    and (
                        values.get("phone_number_id") != channel.phone_number_id
                        or values.get("account_id") != channel.account_id
                        or values.get("queue_id") != str(channel.default_queue_id)
                    )
                )
                steps.append(("provision_channel", channel is not None and not mismatch))
                if mismatch:
                    steps.append(("channel_mismatch", False))
                steps.append(
                    (
                        "verify_meta",
                        bool(channel and (channel.webhook_verified_at or channel.last_event_at)),
                    )
                )
                steps.append(("enable_delivery", bool(channel and channel.send_enabled)))
            else:
                steps.append(("approve_data_policy", all(metadata.get(key) for key in AI_POLICY)))
                steps.append(("enable_ai_adapter", verified and metadata.get("enabled") == "true"))
            response.append(
                {
                    "provider": provider,
                    "configured": row is not None,
                    "version": row.version if row else 0,
                    "updated_at": row.updated_at.isoformat() if row else None,
                    "verification_status": "verified" if verified else "not_verified",
                    "setup_complete": complete,
                    "metadata": metadata,
                    "ai_providers": list(self.ctx.settings.ai_endpoints)
                    if provider == "ai"
                    else [],
                    "channel_id": str(channel.id) if provider == "whatsapp" and channel else None,
                    "webhook_url": (
                        f"{self.ctx.settings.public_origin}/v1/webhooks/whatsapp/{channel.id}"
                        if provider == "whatsapp" and channel
                        else None
                    ),
                    "send_enabled": bool(channel.send_enabled)
                    if provider == "whatsapp" and channel
                    else False,
                    "pending_steps": [code for code, done in steps if not done],
                    "steps": [{"code": code, "done": done} for code, done in steps],
                    "health": self._health(channel, moment) if provider == "whatsapp" else None,
                }
            )
        return {"items": response}

    def _validate_values(self, provider: str, values: dict[str, str]) -> None:
        if provider == "whatsapp":
            for key in ("phone_number_id", "account_id"):
                if key in values and not re.fullmatch(r"[0-9]{1,80}", values[key]):
                    raise PortalError("invalid_integration_fields", 422)
            if "graph_version" in values and not re.fullmatch(
                r"v[0-9]{1,3}\.0", values["graph_version"]
            ):
                raise PortalError("invalid_integration_fields", 422)
            if "queue_id" in values:
                try:
                    queue_id = UUID(values["queue_id"])
                except ValueError:
                    raise PortalError("invalid_integration_fields", 422) from None
                queue = self.db.get(ServiceQueue, queue_id)
                if not queue or queue.tenant_id != self.ctx.tenant_id or not queue.active:
                    raise PortalError("queue_unavailable", 422)
            channel = self.db.scalar(
                select(MessagingChannel).where(MessagingChannel.tenant_id == self.ctx.tenant_id)
            )
            if channel and any(
                key in values and values[key] != expected
                for key, expected in {
                    "phone_number_id": channel.phone_number_id,
                    "account_id": channel.account_id,
                    "queue_id": str(channel.default_queue_id),
                }.items()
            ):
                raise PortalError("channel_mismatch", 409)
        else:
            if "provider" in values and values["provider"] not in self.ctx.settings.ai_endpoints:
                raise PortalError("invalid_integration_fields", 422)
            if "model" in values and len(values["model"]) > 120:
                raise PortalError("invalid_integration_fields", 422)
            if values.get("enabled", "false") not in {"true", "false"}:
                raise PortalError("invalid_integration_fields", 422)
            limits = [
                values.get(name, "4096") for name in ("conversation_tokens", "monthly_tokens")
            ]
            if any(not re.fullmatch(r"[0-9]{1,10}", limit) for limit in limits):
                raise PortalError("invalid_integration_fields", 422)
            if not 4096 <= int(limits[0]) <= int(limits[1]) <= 1_000_000_000:
                raise PortalError("invalid_integration_fields", 422)
            if values.get("enabled") == "true" and not all(
                values.get(key, "").strip() for key in AI_CREDENTIALS | AI_POLICY
            ):
                raise PortalError("integration_incomplete", 409)

    def save(self, provider: str, command: IntegrationDraft) -> dict[str, Any]:
        moment = self.ctx.admin(write=True)
        if (
            provider not in PROVIDER_FIELDS
            or not set(command.credentials) <= PROVIDER_FIELDS[provider]
        ):
            raise PortalError("invalid_integration_fields", 422)
        for key, value in command.credentials.items():
            raw = value.get_secret_value()
            if (
                provider == "ai"
                and key in {"data_policy_reference", "contract_reference"}
                and raw == ""
            ):
                continue
            if not raw.strip() or len(raw) > 4096 or not raw.isprintable():
                raise PortalError("invalid_integration_fields", 422)
            if key in SECRET_FIELDS and ((key != "api_key" and len(raw) < 12) or not raw.isascii()):
                raise PortalError("invalid_integration_fields", 422)
        replay = self.ctx.replay("integration.save", command, provider)
        if replay is not None:
            return replay
        row = self.db.scalar(
            select(IntegrationConfig)
            .where(
                IntegrationConfig.tenant_id == self.ctx.tenant_id,
                IntegrationConfig.provider == provider,
            )
            .with_for_update()
        )
        if command.version != (row.version if row else 0):
            raise PortalError("version_conflict", 409)
        previous = self._values(row, provider)
        provided = {key: value.get_secret_value() for key, value in command.credentials.items()}
        if (
            provider == "ai"
            and previous
            and "provider" in provided
            and provided["provider"] != previous.get("provider")
        ):
            if "api_key" not in provided:
                raise PortalError("integration_incomplete", 409)
            previous = {
                key: value
                for key, value in previous.items()
                if key
                not in AI_APPROVAL
                | {"enabled", "model", "approved_endpoint", "credential_endpoint"}
            }
        values = {**previous, **provided}
        preserve_verification = False
        if provider == "ai":
            endpoint = self.ctx.settings.ai_endpoints.get(values.get("provider", ""))
            if endpoint and previous.get("credential_endpoint") != endpoint:
                same_provider = values.get("provider") == previous.get("provider")
                if (
                    same_provider
                    and previous.get("api_key")
                    and ("api_key" not in provided or command.confirmed_endpoint != endpoint)
                ):
                    raise PortalError("ai_endpoint_changed", 409)
                for key in AI_APPROVAL | {"approved_endpoint", "enabled"}:
                    if key not in provided:
                        values.pop(key, None)
            if endpoint and "api_key" in provided:
                values["credential_endpoint"] = endpoint
            if endpoint and all(provided.get(key) for key in AI_APPROVAL):
                values["approved_endpoint"] = endpoint
            # Empty references explicitly revoke prior approval; omitted fields remain unchanged.
            for key in AI_APPROVAL:
                if values.get(key) == "":
                    values.pop(key)
                    values.pop("approved_endpoint", None)
                    values["enabled"] = "false"
            preserve_verification = bool(
                row
                and row.verified_version == row.version
                and endpoint
                and previous.get("credential_endpoint") == endpoint
                and all(values.get(key) == previous.get(key) for key in AI_CREDENTIALS)
            )
        if provider == "whatsapp":
            # O dono não precisa escolher a versão da API nem inventar o token do webhook.
            values.setdefault("graph_version", DEFAULT_GRAPH_VERSION)
            values.setdefault("verify_token", token())
        self._validate_values(provider, values)
        if (
            provider == "whatsapp"
            and values != previous
            and self.db.scalar(
                select(MessagingChannel.id).where(
                    MessagingChannel.tenant_id == self.ctx.tenant_id,
                    MessagingChannel.send_enabled.is_(True),
                )
            )
        ):
            raise PortalError("pause_delivery_first", 409)
        if (
            provider == "whatsapp"
            and row
            and any(
                values.get(key) != previous.get(key)
                for key in ("app_secret", "verify_token", "graph_version")
            )
        ):
            channel = self.db.scalar(
                select(MessagingChannel).where(MessagingChannel.tenant_id == self.ctx.tenant_id)
            )
            if channel is not None:
                channel.webhook_verified_at = None
                channel.last_event_at = None
        if row is None:
            row = IntegrationConfig(id=uuid4(), tenant_id=self.ctx.tenant_id, provider=provider)
            self.db.add(row)
        row.credentials_ciphertext = seal(
            self.ctx.settings,
            self.ctx.tenant_id,
            "integration",
            row.id,
            provider,
            json.dumps(values, sort_keys=True),
        )
        row.version, row.updated_at = command.version + 1, moment
        if preserve_verification:
            row.verified_version = row.version
        self.ctx.audit("integration.credentials_rotated", row.id)
        return self.ctx.save(
            "integration.save",
            command,
            {
                "provider": provider,
                "configured": True,
                "version": row.version,
                "verification_status": "verified" if preserve_verification else "not_verified",
            },
            provider,
        )

    def provision_channel(self, command: ChannelProvisionDraft) -> dict[str, Any]:
        self.ctx.admin(write=True)
        replay = self.ctx.replay("integration.whatsapp.provision", command)
        if replay is not None:
            return replay
        row = self._config("whatsapp")
        if row is None or command.version != row.version:
            raise PortalError("version_conflict", 409)
        values = self._values(row, "whatsapp")
        if not all(values.get(key) for key in PROVIDER_FIELDS["whatsapp"]):
            raise PortalError("integration_incomplete", 409)
        # O número só é vinculado depois que a Meta confirmou que ele pertence à conta
        # informada: impede que uma clínica bloqueie o número de outra.
        if row.verified_version != row.version:
            raise PortalError("verification_required", 409)
        self._validate_values("whatsapp", values)
        if self.db.scalar(
            select(MessagingChannel.id).where(MessagingChannel.tenant_id == self.ctx.tenant_id)
        ):
            raise PortalError("channel_already_exists", 409)
        # A narrowly scoped, owner-installed DB function is required here.
        # clinic_runtime never receives unrestricted INSERT rights on users.
        result = self.db.scalar(
            text(
                "SELECT public.provision_clinic_whatsapp_channel("
                ":tenant_id,:queue_id,:phone_id,:account_id,:graph_version,:password_hash)"
            ),
            {
                "tenant_id": self.ctx.tenant_id,
                "queue_id": UUID(values["queue_id"]),
                "phone_id": values["phone_number_id"],
                "account_id": values["account_id"],
                "graph_version": values["graph_version"],
                "password_hash": PASSWORDS.hash(token()),
            },
        )
        if not isinstance(result, UUID):
            raise PortalError("channel_provision_failed", 503)
        self.ctx.audit("messaging.channel_provisioned", result)
        return self.ctx.save(
            "integration.whatsapp.provision",
            command,
            {
                "channel_id": str(result),
                "webhook_url": (f"{self.ctx.settings.public_origin}/v1/webhooks/whatsapp/{result}"),
                "send_enabled": False,
            },
        )

    def _get(
        self,
        url: str,
        headers: dict[str, str],
        params: dict[str, str] | None,
        *,
        timeout: float = 8,
    ) -> Any:
        try:
            result = request_json(
                "GET",
                url,
                headers=headers,
                params=params,
                deadline=timeout,
                connect_timeout=min(3, timeout),
            )
        except httpx.HTTPError:
            raise PortalError("provider_unavailable", 503) from None
        if result.status_code != 200:
            raise PortalError("provider_verification_failed", 409)
        try:
            return result.json()
        except ValueError:
            raise PortalError("provider_verification_failed", 409) from None

    def _verify_phone(self, values: dict[str, str]) -> None:
        deadline = time.monotonic() + 15
        base = f"https://graph.facebook.com/{values['graph_version']}"
        headers = {"Authorization": f"Bearer {values['access_token']}"}
        proof = appsecret_proof(values["access_token"], values["app_secret"])
        self._get(
            f"{base}/{values['phone_number_id']}",
            headers,
            {"fields": "id,display_phone_number,verified_name", "appsecret_proof": proof},
        )
        params = {"fields": "id", "limit": "100", "appsecret_proof": proof}
        cursors: set[str] = set()
        for _ in range(50):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PortalError("provider_unavailable", 503)
            numbers = self._get(
                f"{base}/{values['account_id']}/phone_numbers",
                headers,
                params,
                timeout=min(8, remaining),
            )
            if not isinstance(numbers, dict) or not isinstance(numbers.get("data"), list):
                raise PortalError("provider_verification_failed", 409)
            if any(
                isinstance(item, dict) and str(item.get("id")) == values["phone_number_id"]
                for item in numbers["data"]
            ):
                return
            paging = numbers.get("paging") or {}
            if not isinstance(paging, dict):
                raise PortalError("provider_verification_failed", 409)
            if not paging.get("next"):
                raise PortalError("phone_not_in_account", 409)
            page_cursors = paging.get("cursors")
            cursor = page_cursors.get("after") if isinstance(page_cursors, dict) else None
            if (
                not isinstance(cursor, str)
                or not 1 <= len(cursor) <= 2048
                or not cursor.isprintable()
                or cursor in cursors
            ):
                raise PortalError("provider_verification_failed", 409)
            cursors.add(cursor)
            # Use only the cursor. Never forward credentials to the supplied next URL.
            params["after"] = cursor
        raise PortalError("provider_unavailable", 503)

    def verify(self, provider: str, *, expected_version: int | None = None) -> dict[str, str]:
        """Confere as credenciais no provedor e registra a verificação desta versão."""
        self.ctx.validate(roles={"admin"}, recent=True)
        if provider not in PROVIDER_FIELDS:
            raise PortalError("invalid_integration_fields", 422)
        row = self.db.scalar(
            select(IntegrationConfig)
            .where(
                IntegrationConfig.tenant_id == self.ctx.tenant_id,
                IntegrationConfig.provider == provider,
            )
            .with_for_update()
        )
        if row is not None and expected_version != row.version:
            raise PortalError("version_conflict", 409)
        values = self._values(row, provider)
        required = AI_CREDENTIALS if provider == "ai" else PROVIDER_FIELDS[provider]
        if row is None or not all(values.get(key) for key in required):
            raise PortalError("integration_incomplete", 409)
        self._validate_values(provider, values)
        if provider == "whatsapp":
            self._verify_phone(values)
        else:
            endpoint = self.ctx.settings.ai_endpoints[values["provider"]]
            if values.get("credential_endpoint") != endpoint:
                raise PortalError("ai_endpoint_changed", 409)
            adapter = ChatIntent(
                values["model"],
                values["api_key"],
                endpoint,
                openai=values["provider"] == "openai",
            )
            try:
                sample = SafeTurn("Voltar ao menu", "MENU", frozenset(Intent))
                config = AIConfig()
                timeout = config.timeout_seconds
                started = time.monotonic()
                raw = adapter.interpret(
                    sample, timeout_seconds=timeout, max_output_tokens=config.max_output_tokens
                )
                if time.monotonic() - started > timeout:
                    raise PortalError("provider_unavailable", 503)
                result = IntentResult.model_validate_json(raw)
                if (
                    result.intent != Intent.MENU
                    or result.confidence < 0.8
                    or result.needs_clarification
                ):
                    raise ValueError("unexpected_test_intent")
            except httpx.TimeoutException as exc:
                logging.getLogger(__name__).warning(
                    "AI verification timed out: provider=%s error_type=%s",
                    values["provider"],
                    type(exc).__name__,
                )
                raise PortalError("provider_unavailable", 503) from None
            except httpx.RequestError as exc:
                logging.getLogger(__name__).warning(
                    "AI verification transport failure: provider=%s error_type=%s",
                    values["provider"],
                    type(exc).__name__,
                )
                raise PortalError("provider_unavailable", 503) from None
            except httpx.HTTPStatusError as exc:
                logging.getLogger(__name__).warning(
                    "AI verification HTTP failure: provider=%s status=%d",
                    values["provider"],
                    exc.response.status_code,
                )
                if exc.response.status_code == 429 or exc.response.status_code >= 500:
                    raise PortalError("provider_unavailable", 503) from None
                if exc.response.status_code in (401, 403):
                    row.verified_version, row.verified_at = None, None
                    self.ctx.audit("integration.ai_verification_revoked", row.id)
                    raise AIAuthenticationRejected("ai_provider_access_denied", 409) from None
                if exc.response.status_code == 404:
                    raise PortalError("ai_model_unavailable", 409) from None
                raise PortalError("provider_verification_failed", 409) from None
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                logging.getLogger(__name__).warning(
                    "AI verification invalid response: provider=%s error_type=%s",
                    values["provider"],
                    type(exc).__name__,
                )
                raise PortalError("ai_invalid_response", 409) from None
        row.verified_version, row.verified_at = (
            row.version,
            self.ctx.validate(roles={"admin"}, recent=True),
        )
        self.ctx.audit(f"integration.{provider}_verified", row.id)
        return {"provider": provider, "status": "credentials_verified"}

    def set_delivery(self, command: DeliveryDraft) -> dict[str, Any]:
        """Ativa ou pausa o envio de mensagens pelo WhatsApp da clínica."""
        self.ctx.admin(write=True)
        replay = self.ctx.replay("integration.whatsapp.delivery", command)
        if replay is not None:
            return replay
        channel = self.db.scalar(
            select(MessagingChannel).where(MessagingChannel.tenant_id == self.ctx.tenant_id)
        )
        if channel is None:
            raise PortalError("channel_unavailable", 409)
        graph_version = None
        if command.enabled:
            row = self._config("whatsapp")
            values = self._values(row, "whatsapp")
            if (
                row is None
                or row.verified_version != row.version
                or values.get("phone_number_id") != channel.phone_number_id
                or values.get("account_id") != channel.account_id
                or values.get("queue_id") != str(channel.default_queue_id)
            ):
                raise PortalError("verification_required", 409)
            if not (channel.webhook_verified_at or channel.last_event_at):
                raise PortalError("webhook_not_verified", 409)
            graph_version = values["graph_version"]
        changed = self.db.scalar(
            text("SELECT public.set_clinic_whatsapp_delivery(:channel, :enabled, :graph)"),
            {"channel": channel.id, "enabled": command.enabled, "graph": graph_version},
        )
        if not changed:
            raise PortalError("delivery_unavailable", 409)
        self.ctx.audit(
            "messaging.delivery_enabled" if command.enabled else "messaging.delivery_paused",
            channel.id,
        )
        return self.ctx.save(
            "integration.whatsapp.delivery", command, {"send_enabled": command.enabled}
        )
