import asyncio
from collections import deque
from collections.abc import Callable
import time

from fastapi import Request

from app.core.errors import AppError


def get_client_ip(request: Request) -> str:
    """Extract the trusted socket client IP without trusting forwarded headers."""
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


class SlidingWindowRateLimiter:
    """In-memory per-IP sliding-window rate limiter for single-process deployments."""

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        max_keys: int = 10000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._window_seconds = window_seconds
        self._max_keys = max_keys
        self._clock = clock
        self._buckets: dict[tuple[str, str], deque[float]] = {}
        self._lock = asyncio.Lock()

    async def check(self, bucket: str, client_ip: str, limit: int) -> None:
        """Record a request or raise 429 RATE_LIMITED without evicting active buckets."""
        now = self._clock()
        cutoff = now - self._window_seconds
        key = (bucket, client_ip)

        async with self._lock:
            self._prune_expired_buckets(cutoff)
            dq = self._buckets.get(key)
            if dq is None:
                if len(self._buckets) >= self._max_keys:
                    raise AppError(
                        status_code=429,
                        code="RATE_LIMITED",
                        message="Too many authentication requests. Please try again later.",
                    )
                dq = deque()
                self._buckets[key] = dq

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                raise AppError(
                    status_code=429,
                    code="RATE_LIMITED",
                    message="Too many authentication requests. Please try again later.",
                )

            dq.append(now)

    def _prune_expired_buckets(self, cutoff: float) -> None:
        stale_keys = [
            k
            for k, dq in self._buckets.items()
            if not dq or dq[-1] <= cutoff
        ]
        for k in stale_keys:
            del self._buckets[k]

    def clear(self) -> None:
        """Clear all tracked rate-limit buckets (intended for isolated tests)."""
        self._buckets.clear()


auth_rate_limiter = SlidingWindowRateLimiter()
