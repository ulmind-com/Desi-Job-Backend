"""Shared connection-pooled HTTP client for outbound API calls (Stripe, Resend, Groq, OSM, Geo)."""

from __future__ import annotations

from typing import Optional
import httpx

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def get_http_client() -> httpx.AsyncClient:
    """Return a shared, keepalive-pooled AsyncClient for low-latency outbound requests."""
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            limits=httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=30.0,
            ),
            follow_redirects=False,
        )
    return _HTTP_CLIENT


async def close_http_client() -> None:
    """Close shared outbound HTTP connection pool cleanly on app shutdown."""
    global _HTTP_CLIENT
    if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
        await _HTTP_CLIENT.aclose()
    _HTTP_CLIENT = None
