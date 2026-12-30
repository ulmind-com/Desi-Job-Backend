import hashlib
import time
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, Optional, Tuple


@dataclass(frozen=True)
class CachePolicy:
    ttl_seconds: int
    cache_control: str


# Public anonymous read-only cache policies (CDN + backend RAM TTL)
_PUBLIC_CACHE_POLICIES: Tuple[Tuple[str, CachePolicy], ...] = (
    (
        "/api/v1/locations/",
        CachePolicy(
            ttl_seconds=3600,
            cache_control="public, max-age=86400, s-maxage=86400, stale-while-revalidate=604800",
        ),
    ),
    (
        "/api/v1/jobs/seo-index",
        CachePolicy(
            ttl_seconds=120,
            cache_control="public, max-age=600, s-maxage=3600, stale-while-revalidate=7200",
        ),
    ),
    (
        "/api/v1/jobs/filters",
        CachePolicy(
            ttl_seconds=120,
            cache_control="public, max-age=300, s-maxage=1800, stale-while-revalidate=3600",
        ),
    ),
    (
        "/api/v1/jobs",
        CachePolicy(
            ttl_seconds=45,
            cache_control="public, max-age=180, s-maxage=900, stale-while-revalidate=3600",
        ),
    ),
    (
        "/api/v1/categories",
        CachePolicy(
            ttl_seconds=120,
            cache_control="public, max-age=300, s-maxage=600, stale-while-revalidate=1800",
        ),
    ),
    (
        "/api/v1/content",
        CachePolicy(
            ttl_seconds=120,
            cache_control="public, max-age=300, s-maxage=600, stale-while-revalidate=1800",
        ),
    ),
    (
        "/api/v1/analytics/cookie-config",
        CachePolicy(
            ttl_seconds=120,
            cache_control="public, max-age=300, s-maxage=600, stale-while-revalidate=1800",
        ),
    ),
    (
        "/api/v1/billing/monetization-config",
        CachePolicy(
            ttl_seconds=60,
            cache_control="public, max-age=300, s-maxage=900, stale-while-revalidate=3600",
        ),
    ),
    (
        "/api/v1/security/policy",
        CachePolicy(
            ttl_seconds=45,
            cache_control="public, max-age=120, s-maxage=300, stale-while-revalidate=900",
        ),
    ),
)


def match_cache_policy(method: str, path: str) -> Optional[CachePolicy]:
    """Return Layer-1 CachePolicy for cacheable public GET routes, else None."""
    if method != "GET":
        return None
    if path.startswith("/api/v1/jobs/my") or path.startswith("/api/v1/jobs/post-status"):
        return None
    # Single job detail has per-user contact masking / quota metering; cache only /jobs list, /filters, /seo-index
    if path.startswith("/api/v1/jobs/") and not path.startswith(("/api/v1/jobs/filters", "/api/v1/jobs/seo-index")):
        return None
    if path in ("/api/v1/locations/detect", "/api/v1/locations/reverse", "/api/v1/locations/nearby-businesses"):
        return None
    for prefix, policy in _PUBLIC_CACHE_POLICIES:
        if path == prefix or path.startswith(prefix):
            return policy
    return None


class GatewayResponseCache:
    """Bounded LRU + TTL response cache with automatic ETag 304 and prefix invalidation."""

    def __init__(self, max_entries: int = 256, max_body_bytes: int = 524_288) -> None:
        self.max_entries = max(32, int(max_entries or 256))
        self.max_body_bytes = max_body_bytes
        self._entries: OrderedDict[str, Tuple[bytes, str, str, float]] = OrderedDict()
        self.hits = 0
        self.hits_304 = 0
        self.misses = 0

    def get(self, cache_key: str) -> Optional[Tuple[bytes, str, str]]:
        now = time.monotonic()
        item = self._entries.get(cache_key)
        if not item:
            return None
        body, etag, cache_control, expires_at = item
        if now >= expires_at:
            self._entries.pop(cache_key, None)
            return None
        self._entries.move_to_end(cache_key)
        return (body, etag, cache_control)

    def put(
        self,
        cache_key: str,
        body: bytes,
        ttl_seconds: int,
        cache_control: str,
        etag: Optional[str] = None,
    ) -> str:
        computed_etag = etag or f'W/"{hashlib.sha1(body).hexdigest()[:16]}"'
        if len(body) > self.max_body_bytes:
            return computed_etag
        expires_at = time.monotonic() + max(1, ttl_seconds)
        self._entries[cache_key] = (body, computed_etag, cache_control, expires_at)
        self._entries.move_to_end(cache_key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        return computed_etag

    def invalidate_prefixes(self, *prefixes: str) -> int:
        if not prefixes or not self._entries:
            return 0
        to_delete = [
            key
            for key in self._entries.keys()
            if any(key.startswith(p) for p in prefixes)
        ]
        for key in to_delete:
            self._entries.pop(key, None)
        return len(to_delete)

    def clear(self) -> None:
        self._entries.clear()

    def stats(self) -> Dict[str, Any]:
        now = time.monotonic()
        active = sum(1 for _, (_, _, _, exp) in self._entries.items() if exp > now)
        total = self.hits + self.hits_304 + self.misses
        return {
            "cached_entries": active,
            "max_entries": self.max_entries,
            "cache_hits": self.hits,
            "etag_304_hits": self.hits_304,
            "cache_misses": self.misses,
            "hit_ratio_pct": round(((self.hits + self.hits_304) / total) * 100, 1) if total else 0.0,
        }


class SlidingWindowRateLimiter:
    """Layer-2 sliding-window per-IP rate limiter protecting origin CPU and egress."""

    def __init__(
        self,
        *,
        public_get_per_min: int = 120,
        auth_per_min: int = 25,
        write_per_min: int = 50,
        window_seconds: int = 60,
        max_buckets: int = 5000,
    ) -> None:
        self.public_get_per_min = max(10, int(public_get_per_min or 120))
        self.auth_per_min = max(5, int(auth_per_min or 25))
        self.write_per_min = max(10, int(write_per_min or 50))
        self.window_seconds = max(10, int(window_seconds or 60))
        self.max_buckets = max(500, int(max_buckets or 5000))
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self.blocked_count = 0

    def _classify(self, method: str, path: str) -> Tuple[str, int]:
        if path.startswith(("/api/v1/auth/", "/api/v1/security/request-email-access", "/api/v1/security/verify-email-access")):
            return ("auth", self.auth_per_min)
        if method not in ("GET", "HEAD"):
            return ("write", self.write_per_min)
        return ("read", self.public_get_per_min)

    def _prune_if_needed(self, now: float) -> None:
        if len(self._buckets) <= self.max_buckets:
            return
        cutoff = now - self.window_seconds
        stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] < cutoff]
        for k in stale:
            self._buckets.pop(k, None)
        while len(self._buckets) > self.max_buckets:
            oldest_key = next(iter(self._buckets))
            self._buckets.pop(oldest_key, None)

    def check(self, ip: str, method: str, path: str) -> Tuple[bool, int, int, int]:
        """Return (allowed, limit, remaining, retry_after_seconds)."""
        norm_ip = (ip or "unknown").strip() or "unknown"
        tier, limit = self._classify(method, path)
        bucket_key = f"{tier}:{norm_ip}"
        now = time.monotonic()
        cutoff = now - self.window_seconds

        dq = self._buckets[bucket_key]
        while dq and dq[0] < cutoff:
            dq.popleft()

        if len(dq) >= limit:
            retry_after = max(1, int(self.window_seconds - (now - dq[0])) + 1)
            self.blocked_count += 1
            return (False, limit, 0, retry_after)

        dq.append(now)
        self._prune_if_needed(now)
        remaining = max(0, limit - len(dq))
        return (True, limit, remaining, 0)

    def stats(self) -> Dict[str, Any]:
        return {
            "active_buckets": len(self._buckets),
            "blocked_429_count": self.blocked_count,
            "limits_per_min": {
                "public_get": self.public_get_per_min,
                "auth": self.auth_per_min,
                "write": self.write_per_min,
            },
        }


gateway_cache = GatewayResponseCache()
rate_limiter = SlidingWindowRateLimiter()
