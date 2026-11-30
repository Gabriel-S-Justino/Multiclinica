"""Bound the synchronous caller's wait for cancellable HTTP I/O."""

import asyncio
import socket
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import httpx

_dns = ThreadPoolExecutor(max_workers=4, thread_name_prefix="provider-dns")
MAX_RESPONSE_BYTES = 64 * 1024


class _ProviderLoop(asyncio.SelectorEventLoop):
    async def getaddrinfo(
        self,
        host: str | bytes | None,
        port: bytes | str | int | None,
        *,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        lookup = partial(socket.getaddrinfo, host, port, family, type, proto, flags)
        return await self.run_in_executor(_dns, lookup)


def post_json(
    url: str,
    *,
    headers: dict[str, str],
    body: dict[str, Any],
    deadline: float,
    connect_timeout: float | None = None,
) -> httpx.Response:
    return request_json(
        "POST",
        url,
        headers=headers,
        body=body,
        deadline=deadline,
        connect_timeout=connect_timeout,
    )


def request_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
    deadline: float,
    connect_timeout: float | None = None,
) -> httpx.Response:
    async def request() -> httpx.Response:
        async with asyncio.timeout(deadline):
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(deadline, connect=connect_timeout or deadline),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream(
                    method, url, headers=headers, json=body, params=params
                ) as response:
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise httpx.RequestError("Provider response too large")
                        content.extend(chunk)
                    response_headers = response.headers.copy()
                    for name in ("content-encoding", "content-length", "transfer-encoding"):
                        response_headers.pop(name, None)
                    return httpx.Response(
                        response.status_code,
                        headers=response_headers,
                        content=bytes(content),
                        request=response.request,
                    )

    loop = _ProviderLoop()
    try:
        # Closing this call's loop does not wait for a blocking OS DNS lookup.
        return loop.run_until_complete(request())
    except TimeoutError:
        raise httpx.ReadTimeout("Provider request deadline exceeded") from None
    finally:
        loop.close()
