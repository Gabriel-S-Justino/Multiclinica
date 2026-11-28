"""Synthetic regression tests for integration onboarding; no provider network calls."""

import asyncio
import secrets
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import Select

from backend.application.ai_boundary import Intent, SafeTurn
from backend.application.integrations import Integrations
from backend.application.portal_access import PortalError
from backend.application.portal_commands import IntegrationDraft
from backend.config import Settings
from backend.infrastructure.chat_intent import ChatIntent
from backend.infrastructure.fields import unseal
from backend.infrastructure.portal_models import IntegrationConfig, ServiceQueue


class FakeDB:
    def __init__(self, tenant_id):
        self.rows: list[IntegrationConfig] = []
        self.tenant_id = tenant_id
        self.queue = ServiceQueue(
            id=uuid4(),
            tenant_id=tenant_id,
            name="synthetic queue",
            kind="general",
            active=True,
            hours=[],
            outside_hours_notice="offline",
            version=1,
        )

    def get(self, model, row_id):
        if model is ServiceQueue and row_id == self.queue.id:
            return self.queue
        return None

    def scalars(self, statement):
        if "FROM integration_configs" in str(statement):
            return self.rows
        return []

    def scalar(self, statement, *_args):
        if isinstance(statement, Select) and "FROM integration_configs" in str(statement):
            return next(iter(self.rows), None)
        return None

    def add(self, row):
        if isinstance(row, IntegrationConfig) and row not in self.rows:
            self.rows.append(row)


def new_context():
    tenant_id = uuid4()
    db = FakeDB(tenant_id)
    settings = Settings(
        app_env="test",
        database_url=SecretStr("postgresql+psycopg://test:unused@localhost/test"),
        public_origin="https://example.invalid",
        token_key=SecretStr(secrets.token_hex(40)),
        field_key=SecretStr(Fernet.generate_key().decode()),
    )
    ctx = SimpleNamespace(
        tenant_id=tenant_id,
        db=db,
        settings=settings,
        admin=lambda **_kwargs: datetime.now(UTC),
        replay=lambda *_args: None,
        audit=lambda *_args: None,
        save=lambda _op, _command, result, *_args: result,
    )
    return ctx


def test_credential_settings_are_sealed_and_never_exposed():
    ctx = new_context()
    integration = Integrations(ctx)
    values = {
        "phone_number_id": "1234567890",
        "account_id": "9876543210",
        "graph_version": "v25.0",
        "queue_id": str(ctx.db.queue.id),
        "access_token": "synthetic-access-token-012345",
        "app_secret": "synthetic-app-secret-012345",  # pragma: allowlist secret (fixture sintética)
        "verify_token": "synthetic-verify-token-012345",  # pragma: allowlist secret (fixture sintética)
    }
    result = integration.save(
        "whatsapp", IntegrationDraft(version=0, idempotency_key=str(uuid4()), credentials=values)
    )
    assert result["configured"]
    row = ctx.db.rows[0]
    assert values["access_token"] not in row.credentials_ciphertext
    exposed = integration.list()["items"]
    whatsapp = next(item for item in exposed if item["provider"] == "whatsapp")
    assert whatsapp["setup_complete"]
    assert whatsapp["metadata"]["phone_number_id"] == values["phone_number_id"]
    assert whatsapp["metadata"]["queue_id"] == values["queue_id"]
    assert whatsapp["channel_id"] is None
    assert whatsapp["send_enabled"] is False
    assert "provision_channel" in whatsapp["pending_steps"]
    assert values["access_token"] not in str(exposed)
    assert values["app_secret"] not in str(exposed)
    # O token do webhook é mostrado ao dono para ser colado na Meta.
    assert whatsapp["metadata"]["verify_token"] == values["verify_token"]
    assert whatsapp["verification_status"] == "not_verified"
    assert [step["code"] for step in whatsapp["steps"]] == [
        "fill_credentials",
        "verify_credentials",
        "provision_channel",
        "verify_meta",
        "enable_delivery",
    ]
    assert whatsapp["steps"][0]["done"] and not whatsapp["steps"][1]["done"]


def test_whatsapp_defaults_api_version_and_webhook_token():
    ctx = new_context()
    integration = Integrations(ctx)
    values = {
        "phone_number_id": "1234567890",
        "account_id": "9876543210",
        "queue_id": str(ctx.db.queue.id),
        "access_token": "synthetic-access-token-012345",
        "app_secret": "synthetic-app-secret-012345",  # pragma: allowlist secret (fixture sintética)
    }
    integration.save(
        "whatsapp", IntegrationDraft(version=0, idempotency_key=str(uuid4()), credentials=values)
    )
    whatsapp = next(item for item in integration.list()["items"] if item["provider"] == "whatsapp")
    assert whatsapp["setup_complete"]
    assert whatsapp["metadata"]["graph_version"] == "v25.0"
    assert len(whatsapp["metadata"]["verify_token"]) >= 20


def test_metadata_update_preserves_existing_secrets():
    ctx = new_context()
    integration = Integrations(ctx)
    initial = {
        "provider": "openai",
        "model": "synthetic-model",
        "api_key": "synthetic-api-token-000000",  # pragma: allowlist secret (fixture sintética)
    }
    integration.save(
        "ai", IntegrationDraft(version=0, idempotency_key=str(uuid4()), credentials=initial)
    )
    integration.save(
        "ai",
        IntegrationDraft(
            version=1, idempotency_key=str(uuid4()), credentials={"model": "next-model"}
        ),
    )
    row = ctx.db.rows[0]
    values = unseal(
        ctx.settings, ctx.tenant_id, "integration", row.id, "ai", row.credentials_ciphertext
    )
    assert "synthetic-api-token-000000" in values
    exposed = integration.list()["items"]
    ai = next(item for item in exposed if item["provider"] == "ai")
    assert ai["metadata"]["model"] == "next-model"
    assert ai["setup_complete"] is True
    assert ai["pending_steps"] == [
        "verify_credentials",
        "approve_data_policy",
        "enable_ai_adapter",
    ]
    assert "synthetic-api-token-000000" not in str(exposed)


def test_revoking_ai_policy_removes_references_and_disables_ai():
    ctx = new_context()
    service = Integrations(ctx)
    initial = {
        "provider": "openai",
        "model": "model",
        "api_key": secrets.token_hex(16),
        "enabled": "true",
        "data_policy_reference": "policy",
        "contract_reference": "contract",
        "monthly_tokens": "4096",
        "conversation_tokens": "4096",
    }
    service.save(
        "ai", IntegrationDraft(version=0, idempotency_key=str(uuid4()), credentials=initial)
    )
    service.save(
        "ai",
        IntegrationDraft(
            version=1,
            idempotency_key=str(uuid4()),
            credentials={
                "enabled": "false",
                "data_policy_reference": "",
                "contract_reference": "",
            },
        ),
    )
    item = next(item for item in service.list()["items"] if item["provider"] == "ai")
    assert item["metadata"]["enabled"] == "false"
    assert "data_policy_reference" not in item["metadata"]
    assert "contract_reference" not in item["metadata"]
    assert "approve_data_policy" in item["pending_steps"]


@pytest.mark.parametrize("verified_version", [None, 1])
def test_unverified_ai_never_reaches_provider(monkeypatch, verified_version):
    from backend.application.messaging_intent import menu_intent

    row = SimpleNamespace(version=2, verified_version=verified_version)
    db = SimpleNamespace(scalar=lambda _query: row)
    monkeypatch.setattr(
        "backend.application.messaging_intent.unseal",
        lambda *_args: pytest.fail("Unverified credentials must not be used"),
    )
    result = menu_intent(db, None, None, uuid4(), uuid4(), "event", "quero marcar")
    assert result.value == "unknown"


def test_ai_verification_rejects_a_different_saved_version(monkeypatch):
    ctx = new_context()
    ctx.validate = ctx.admin
    service = Integrations(ctx)
    key = secrets.token_hex(16)
    for version, model in [(0, "model-a"), (1, "model-b")]:
        service.save(
            "ai",
            IntegrationDraft(
                version=version,
                idempotency_key=str(uuid4()),
                credentials={
                    "provider": "openai",
                    "model": model,
                    "api_key": key,
                },
            ),
        )
    monkeypatch.setattr(
        "backend.infrastructure.chat_intent.ChatIntent.interpret",
        lambda *_args, **_kwargs: pytest.fail("must reject before contacting provider"),
    )
    with pytest.raises(PortalError) as error:
        service.verify("ai", expected_version=1)
    assert error.value.code == "version_conflict"


def test_ai_verification_rejects_responses_slower_than_runtime(monkeypatch):
    ctx = new_context()
    ctx.validate = ctx.admin
    service = Integrations(ctx)
    service.save(
        "ai",
        IntegrationDraft(
            version=0,
            idempotency_key=str(uuid4()),
            credentials={
                "provider": "openai",
                "model": "model",
                "api_key": secrets.token_hex(16),
            },
        ),
    )
    clock = iter([0, 6])
    monkeypatch.setattr("backend.application.integrations.time.monotonic", lambda: next(clock))
    monkeypatch.setattr(
        "backend.infrastructure.chat_intent.ChatIntent.interpret",
        lambda *_args, **_kwargs: '{"intent":"menu","confidence":1,"needs_clarification":false}',
    )
    with pytest.raises(PortalError) as error:
        service.verify("ai", expected_version=1)
    assert error.value.code == "provider_unavailable"
    assert ctx.db.rows[0].verified_version is None


def test_custom_provider_verifies_model_and_requires_own_key_on_switch(monkeypatch):
    ctx = new_context()
    ctx.validate = ctx.admin
    ctx.settings.ai_extra_endpoints = {"clinica": "https://gateway.example/v1/"}
    service = Integrations(ctx)

    def save(version, **credentials):
        return service.save(
            "ai",
            IntegrationDraft(
                version=version, idempotency_key=str(uuid4()), credentials=credentials
            ),
        )

    save(0, provider="openai", model="prior", api_key=secrets.token_hex(16))
    with pytest.raises(PortalError):
        save(1, provider="clinica", model="empresa/modelo:teste")
    new_key = secrets.token_hex(16)
    save(1, provider="clinica", model="empresa/modelo:teste", api_key=new_key)
    item = next(item for item in service.list()["items"] if item["provider"] == "ai")
    assert "clinica" in item["ai_providers"]
    assert new_key not in str(item)
    content = '{"intent":"menu","confidence":1,"needs_clarification":false}'

    async def respond(self, url, *, headers, json):
        assert url == "https://gateway.example/v1/chat/completions"
        assert headers["Authorization"] == "Bearer " + new_key
        assert json["model"] in {"empresa/modelo:teste", "incompatible"}
        assert json["messages"][-1]["content"] == "Voltar ao menu"
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 42}},
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", respond)
    assert service.verify("ai", expected_version=2)["status"] == "credentials_verified"
    assert save(2, monthly_tokens="8192")["verification_status"] == "verified"
    assert ctx.db.rows[0].verified_version == 3
    save(3, model="incompatible")
    content = '{"intent":"book","confidence":0.01,"needs_clarification":true}'
    with pytest.raises(PortalError):
        service.verify("ai", expected_version=4)
    assert ctx.db.rows[0].verified_version != ctx.db.rows[0].version


def test_changed_endpoint_requires_fresh_key_and_explicit_confirmation(monkeypatch):
    ctx = new_context()
    ctx.validate = ctx.admin
    ctx.settings.ai_extra_endpoints = {"clinic": "https://original.invalid/v1"}
    service = Integrations(ctx)

    def save(version, *, confirmation=None, key="test-key"):
        return service.save(
            "ai",
            IntegrationDraft(
                version=version,
                idempotency_key=str(uuid4()),
                confirmed_endpoint=confirmation,
                credentials={"provider": "clinic", "model": "model", "api_key": key},
            ),
        )

    save(0)
    destination = "https://replacement.invalid/v1"
    ctx.settings.ai_extra_endpoints = {"clinic": destination}
    monkeypatch.setattr(ChatIntent, "interpret", lambda *_a, **_kw: pytest.fail("unexpected call"))
    with pytest.raises(PortalError, match="ai_endpoint_changed"):
        service.verify("ai", expected_version=1)
    with pytest.raises(PortalError, match="ai_endpoint_changed"):
        save(1, confirmation="https://original.invalid/v1")
    item = next(item for item in service.list()["items"] if item["provider"] == "ai")
    assert item["metadata"]["current_endpoint"] == destination
    assert item["metadata"]["enabled"] == "false"
    assert save(1, confirmation=destination, key="replacement-test-key")["version"] == 2


def test_adapter_cancels_a_slow_response_even_with_regular_progress(monkeypatch):
    cancelled = False

    async def post(*_args, **_kwargs):
        nonlocal cancelled
        try:
            for _ in range(20):
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    adapter = ChatIntent("model", "test-key", "https://test.invalid/v1", openai=False)
    with pytest.raises(httpx.ReadTimeout):
        adapter.interpret(
            SafeTurn("Voltar ao menu", "MENU", frozenset(Intent)),
            timeout_seconds=0.05,
            max_output_tokens=128,
        )
    assert cancelled


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        ("timeout", 503),
        ("connection", 503),
        (429, 503),
        (503, 503),
        (401, 409),
        (404, 409),
    ],
)
def test_ai_verification_classifies_failures(monkeypatch, caplog, failure, expected_status):
    ctx = new_context()
    ctx.validate = ctx.admin
    service = Integrations(ctx)
    key = secrets.token_hex(16)
    service.save(
        "ai",
        IntegrationDraft(
            version=0,
            idempotency_key=str(uuid4()),
            credentials={"provider": "gemini", "model": "synthetic-model", "api_key": key},
        ),
    )

    def fail(self, turn, *, timeout_seconds, max_output_tokens):
        assert timeout_seconds == 5
        assert max_output_tokens == 128
        request = httpx.Request("POST", self.url)
        if failure == "timeout":
            raise httpx.ReadTimeout(key, request=request)
        if failure == "connection":
            raise httpx.ConnectError(key, request=request)
        response = httpx.Response(failure, request=request)
        raise httpx.HTTPStatusError(key, request=request, response=response)

    monkeypatch.setattr("backend.infrastructure.chat_intent.ChatIntent.interpret", fail)
    with pytest.raises(PortalError) as caught:
        service.verify("ai", expected_version=1)
    assert caught.value.status == expected_status
    assert key not in caplog.text
    assert "AI verification" in caplog.text
    expected_code = {
        "timeout": "provider_unavailable",
        "connection": "provider_unavailable",
        429: "provider_unavailable",
        503: "provider_unavailable",
        401: "ai_provider_access_denied",
        404: "ai_model_unavailable",
    }[failure]
    assert caught.value.code == expected_code
    item = next(item for item in service.list()["items"] if item["provider"] == "ai")
    assert item["verification_status"] == "not_verified"


def test_deadline_does_not_wait_for_blocking_resolver(monkeypatch):
    import threading

    release = threading.Event()
    started = threading.Event()

    def blocking_dns(*_args):
        started.set()
        release.wait(timeout=2)
        raise OSError("synthetic")

    async def post(*_args, **_kwargs):
        await asyncio.get_running_loop().getaddrinfo("synthetic.invalid", 443)

    monkeypatch.setattr("backend.infrastructure.http_deadline.socket.getaddrinfo", blocking_dns)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    adapter = ChatIntent("model", "fixture", "https://test.invalid/v1", openai=False)
    from time import monotonic

    before = monotonic()
    try:
        with pytest.raises(httpx.ReadTimeout):
            adapter.interpret(
                SafeTurn("menu", "MENU", frozenset(Intent)),
                timeout_seconds=0.15,
                max_output_tokens=128,
            )
        assert started.is_set() and monotonic() - before < 1
    finally:
        release.set()
