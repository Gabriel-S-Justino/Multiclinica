import hashlib
import hmac
import json
from uuid import uuid4

import httpx
import pytest

from backend.infrastructure.whatsapp import CloudAPI, ProviderFailure, verify_signature


def test_signature_is_over_exact_raw_bytes():
    material = uuid4().hex
    raw = b'{"message":"synthetic"}'
    signature = "sha256=" + hmac.new(material.encode(), raw, hashlib.sha256).hexdigest()
    assert verify_signature(raw, signature, material)
    assert not verify_signature(raw + b" ", signature, material)
    assert not verify_signature(raw, signature, uuid4().hex)


@pytest.mark.parametrize(
    "status,payload,error,retryable,ambiguous",
    [
        (200, {"messages": [{"id": "wamid-fixture"}]}, None, False, False),
        (200, {"messages": []}, "delivery_unknown", False, True),
        (429, {}, "provider_throttled", True, False),
        (500, {}, "delivery_unknown", False, True),
        (400, {}, "provider_rejected", False, False),
        (400, {"error": {"code": 190}}, "provider_unauthorized", False, False),
        (400, {"error": {"code": 130429}}, "provider_throttled", True, False),
        (302, {}, "provider_rejected", False, False),
    ],
)
def test_cloud_adapter_fixed_endpoint_payload_and_failure_classification(
    monkeypatch, status, payload, error, retryable, ambiguous
):
    calls = []
    material = uuid4().hex

    class Client:
        def __init__(self, **options):
            assert options["follow_redirects"] is False and options["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return httpx.Response(status, content=json.dumps(payload).encode())

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    provider = CloudAPI("100", "v1.0", material)  # synthetic version, not a supported-version claim
    if error:
        with pytest.raises(ProviderFailure) as caught:
            provider.send_text("+15550000000", "Mensagem sintética")
        assert caught.value.code == error
        assert caught.value.retryable is retryable and caught.value.ambiguous is ambiguous
    else:
        assert provider.send_text("+15550000000", "Mensagem sintética") == "wamid-fixture"
    url, request = calls[0]
    assert url == "https://graph.facebook.com/v1.0/100/messages"
    assert request["json"]["text"]["preview_url"] is False
    assert request["json"]["to"] == "15550000000"


def test_network_error_is_ambiguous(monkeypatch):
    class Client:
        def __init__(self, **options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("synthetic")

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    with pytest.raises(ProviderFailure) as caught:
        CloudAPI("100", "v1.0", uuid4().hex).send_text("+15550000000", "Mensagem sintética")
    assert caught.value.ambiguous and not caught.value.retryable


@pytest.mark.parametrize(
    "version,number,destination",
    [
        ("https://foreign.invalid", "100", "+15550000000"),
        ("v1.0", "../foreign", "+15550000000"),
        ("v1.0", "100", "https://foreign.invalid"),
    ],
)
def test_configuration_cannot_select_another_host_or_recipient_scheme(version, number, destination):
    with pytest.raises(ProviderFailure):
        CloudAPI(number, version, uuid4().hex).send_text(destination, "Mensagem sintética")


def test_reschedule_uses_approved_template_and_positional_body(monkeypatch):
    captured = {}

    async def post(self, url, **kwargs):
        captured.update(kwargs["json"])
        return httpx.Response(200, json={"messages": [{"id": "wamid-test"}]})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    parameters = ["Dra. Ana", "15/12/2026", "14:30"]
    result = CloudAPI("100", "v1.0", uuid4().hex, callback_id="dispatch-fixture").send_reschedule(
        "+15550000000", parameters
    )
    assert result == "wamid-test"
    assert captured["type"] == "template" and captured["to"] == "15550000000"
    assert captured["biz_opaque_callback_data"] == "dispatch-fixture"
    assert captured["template"] == {
        "name": "consulta_remarcada",
        "language": {"code": "pt_BR"},
        "components": [
            {"type": "body", "parameters": [{"type": "text", "text": p} for p in parameters]}
        ],
    }
