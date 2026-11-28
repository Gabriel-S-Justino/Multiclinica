"""Cloud API boundary. No logging of provider bodies, recipients or credentials."""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from backend.infrastructure.http_deadline import post_json


class ProviderFailure(Exception):
    def __init__(
        self, code: str, *, retryable: bool = False, ambiguous: bool = False, retry_after: int = 0
    ):
        self.code, self.retryable, self.ambiguous = code, retryable, ambiguous
        self.retry_after = retry_after
        super().__init__(code)


class WhatsAppProvider(Protocol):
    def send_text(self, destination: str, text: str) -> str: ...

    def send_reschedule(self, destination: str, parameters: list[str]) -> str: ...


def verify_signature(raw: bytes, signature: str, app_secret: str) -> bool:
    expected = "sha256=" + hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
    # Comparar bytes evita TypeError (e erro 500) com cabeçalhos fora de ASCII.
    return bool(app_secret) and hmac.compare_digest(
        expected.encode(), signature.encode("utf-8", "replace")
    )


@dataclass(frozen=True)
class CloudAPI:
    phone_number_id: str
    graph_version: str
    access_token: str
    callback_id: str | None = None

    def send_text(self, destination: str, text: str) -> str:
        if not 1 <= len(text) <= 4000:
            raise ProviderFailure("invalid_message")
        return self._send(
            destination, {"type": "text", "text": {"body": text, "preview_url": False}}
        )

    def send_reschedule(self, destination: str, parameters: list[str]) -> str:
        return self._send(
            destination,
            {
                "type": "template",
                "template": {
                    "name": "consulta_remarcada",
                    "language": {"code": "pt_BR"},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [{"type": "text", "text": value} for value in parameters],
                        }
                    ],
                },
            },
        )

    def _send(self, destination: str, payload_fields: dict[str, Any]) -> str:
        if not re.fullmatch(r"v[0-9]{1,3}\.0", self.graph_version) or not re.fullmatch(
            r"[0-9]{1,80}", self.phone_number_id
        ):
            raise ProviderFailure("provider_configuration")
        if not re.fullmatch(r"\+[1-9][0-9]{7,14}", destination):
            raise ProviderFailure("invalid_message")
        try:
            body = {"messaging_product": "whatsapp", "to": destination[1:], **payload_fields}
            if self.callback_id:
                body["biz_opaque_callback_data"] = self.callback_id
            response = post_json(
                f"https://graph.facebook.com/{self.graph_version}/{self.phone_number_id}/messages",
                headers={"Authorization": f"Bearer {self.access_token}"},
                body=body,
                deadline=7,
                connect_timeout=4,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # A conexão nem chegou a ser aberta: a Meta não recebeu nada, então é seguro reenviar.
            raise ProviderFailure("connection_failed", retryable=True) from None
        except httpx.HTTPError:
            raise ProviderFailure("delivery_unknown", ambiguous=True) from None
        if response.status_code >= 500:
            raise ProviderFailure("delivery_unknown", ambiguous=True)
        if response.status_code != 200:
            code = _error_code(response)
            if response.status_code == 429 or code in {4, 17, 80007, 130429, 131056}:
                header = response.headers.get("Retry-After", "")
                delay = min(int(header), 3600) if re.fullmatch(r"[0-9]{1,10}", header) else 0
                raise ProviderFailure("provider_throttled", retryable=True, retry_after=delay)
            if response.status_code in {401, 403} or code in {10, 190, 200}:
                raise ProviderFailure("provider_unauthorized")
            raise ProviderFailure("provider_rejected")
        try:
            payload: Any = json.loads(response.content)
            result = payload["messages"][0]["id"]
            if not isinstance(result, str) or not 1 <= len(result) <= 180:
                raise ValueError
            return result
        except (ValueError, TypeError, KeyError, IndexError):
            raise ProviderFailure("delivery_unknown", ambiguous=True) from None


def _error_code(response: httpx.Response) -> int | None:
    try:
        value = response.json()["error"]["code"]
    except (ValueError, TypeError, KeyError):
        return None
    return value if type(value) is int else None
