"""Bounded HTTP requests for consultation providers."""

import asyncio
import json
from typing import Literal

import httpx


type ProviderReason = Literal["invalid_model_output", "output_truncated", "timeout", "upstream_http_error"]


class ProviderUnavailable(Exception):
    """Retain a controlled failure category across provider boundaries."""

    def __init__(self, reason: ProviderReason = "invalid_model_output") -> None:
        """Use a stable reason with no upstream exception text."""
        self.reason: ProviderReason = reason
        super().__init__(reason)


async def bounded_request(
    transport: httpx.AsyncBaseTransport,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, object] | None = None,
    timeout: float,
    max_bytes: int,
) -> tuple[bytes, str]:
    """Use a configured transport without redirects, proxies or unbounded buffering."""
    try:
        async with asyncio.timeout(timeout):
            # Use the deployment-owned transport directly. AsyncClient's INFO
            # access log would otherwise include signed attachment URLs.
            request = httpx.Request(method, url, headers={**headers, "Accept-Encoding": "identity"}, json=payload)
            response = await transport.handle_async_request(request)
            try:
                if not response.is_success:
                    raise ProviderUnavailable("upstream_http_error")
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ProviderUnavailable
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > max_bytes:
                        raise ProviderUnavailable
                    body.extend(chunk)
                return bytes(body), response.headers.get("content-type", "").split(";", 1)[0].lower()
            finally:
                await response.aclose()
    except (httpx.TimeoutException, TimeoutError):
        raise ProviderUnavailable("timeout") from None
    except (httpx.HTTPError, ValueError):
        raise ProviderUnavailable("upstream_http_error") from None


def parse_json(body: bytes | str) -> object:
    """Parse untrusted JSON without retaining its values in exception messages."""
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        raise ProviderUnavailable from None
