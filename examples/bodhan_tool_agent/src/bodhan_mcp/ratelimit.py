"""Per-model client-side rate limiting driven by Bodhan's ``x-ratelimit-*`` response headers.

Bodhan documents ``x-ratelimit-limit-requests`` (requests per window) and
``x-ratelimit-limit-parallel-requests`` on every response, and retries count against the request
limit. The live gateway sends them as ``x-ratelimit-api_key-limit-requests`` and
``x-ratelimit-api_key-limit-max_parallel_requests`` (seen on the translate chat route); both spellings
are read. Models whose responses carry no limits keep ``max_parallel``. ``ModelLimiter`` keeps the client inside those limits instead of discovering them through
429s:

* probe first: one request at a time until the first response for the model arrives, then a
  parallel cap of ``min(max_parallel, x-ratelimit-limit-parallel-requests)``
* a sliding window of request starts (rejected requests and retries included) capped at
  ``x-ratelimit-limit-requests`` per ``window_s``
* ``x-ratelimit-remaining-requests: 0`` blocks new starts until ``x-ratelimit-reset-requests``
* a 429 halves the parallel cap and blocks new starts until ``Retry-After``, else until the oldest
  start leaves the window, else for a fallback backoff. A model that sends no limit headers (the
  live ASR route) gets an inferred limit instead: a 429 after n successes in the window sets the
  request limit to n, and it is forgotten after two windows without a 429. The cap climbs back by one after ``cap``
  consecutive successes (AIMD)
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

_UNIT_S = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration(s: str | None) -> float | None:
    """Seconds in ``"12"``, ``"1.5"``, ``"250ms"``, ``"6s"``, ``"1m30s"``, ``"6m0s"``; None otherwise."""
    if s is None:
        return None
    s = s.strip()
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        pass
    else:
        return v if v >= 0 else None
    parts = _PART.findall(s)
    if not parts or "".join(n + u for n, u in parts) != s:
        return None
    return sum(float(n) * _UNIT_S[u] for n, u in parts)


# The documented names first, then the names the live gateway sends (seen 2026-12-01 on chat completions).
PARALLEL_LIMIT = ("x-ratelimit-limit-parallel-requests", "x-ratelimit-api_key-limit-max_parallel_requests")
REQUESTS_LIMIT = ("x-ratelimit-limit-requests", "x-ratelimit-api_key-limit-requests")
REQUESTS_REMAINING = ("x-ratelimit-remaining-requests", "x-ratelimit-api_key-remaining-requests")
REQUESTS_RESET = ("x-ratelimit-reset-requests", "x-ratelimit-api_key-reset-requests")


def _header(headers: Mapping[str, str], names: tuple[str, ...]) -> str | None:
    for name in names:
        v = headers.get(name)
        if v is not None:
            return v
    return None


def _positive_int(v: str | None) -> int | None:
    try:
        n = int(float(v)) if v is not None else 0
    except ValueError:
        return None
    return n if n > 0 else None


class ModelLimiter:
    def __init__(self, max_parallel: int, window_s: float = 60.0) -> None:
        self.max_parallel = max(1, max_parallel)
        self.window_s = window_s
        self._margin = min(0.25, window_s * 0.02)  # slack for request-start skew against the server's window
        self.ceiling = self.max_parallel
        self.cap = 1  # probe first: one request until the first response arrives
        self.parallel_limit_header: int | None = None
        self.requests_limit_header: int | None = None
        self.requests_limit_inferred: int | None = None  # learned from a 429 when no header gives the limit
        self.throttled_429 = 0
        self.waits = 0
        self.wait_s_total = 0.0
        self._probed = False
        self._inflight = 0
        self._streak = 0
        self._starts: deque[float] = deque()
        self._ok: deque[float] = deque()  # completion times of successful requests
        self._last_429 = 0.0
        self._blocked_until = 0.0
        self._cond: asyncio.Condition | None = None

    def _condition(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    def _prune(self, now: float) -> None:
        while self._starts and self._starts[0] <= now - self.window_s - self._margin:
            self._starts.popleft()
        while self._ok and self._ok[0] <= now - self.window_s:
            self._ok.popleft()
        if self.requests_limit_inferred and now - self._last_429 > 2 * self.window_s:
            self.requests_limit_inferred = None  # two windows without a 429: stop assuming the old limit

    def request_limit(self) -> int | None:
        known = [v for v in (self.requests_limit_header, self.requests_limit_inferred) if v]
        return min(known) if known else None

    def _start_delay(self, now: float) -> float:
        if now < self._blocked_until:
            return self._blocked_until - now
        self._prune(now)
        limit = self.request_limit()
        if limit and len(self._starts) >= limit:
            return self._starts[0] + self.window_s + self._margin - now
        return 0.0

    def _block(self, until: float) -> None:
        self._blocked_until = max(self._blocked_until, until)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Wait for an in-flight slot and window budget, then record the request start."""
        cond = self._condition()
        t0 = time.monotonic()
        waited = False
        async with cond:
            while True:
                if self._inflight >= self.cap:
                    waited = True
                    await cond.wait()
                    continue
                delay = self._start_delay(time.monotonic())
                if delay > 0:
                    waited = True
                    try:
                        await asyncio.wait_for(cond.wait(), delay)
                    except TimeoutError:
                        pass
                    continue
                break
            self._inflight += 1
            self._starts.append(time.monotonic())
        if waited:
            self.waits += 1
            self.wait_s_total += time.monotonic() - t0
        try:
            yield
        finally:
            self._inflight -= 1
            async with cond:
                cond.notify_all()

    def observe(self, headers: Mapping[str, str], status: int, *, budget_hit: bool, retry_after_cap_s: float,
                fallback_backoff_s: float) -> None:
        """Update the limits from one response (success or error) for this model."""
        now = time.monotonic()
        par = _positive_int(_header(headers, PARALLEL_LIMIT))
        if par:
            self.parallel_limit_header = par
        req = _positive_int(_header(headers, REQUESTS_LIMIT))
        if req:
            self.requests_limit_header = req
        self.ceiling = min(self.max_parallel, self.parallel_limit_header) if self.parallel_limit_header else self.max_parallel
        if not self._probed:
            self._probed = True
            self.cap = self.ceiling
        self.cap = min(self.cap, self.ceiling)

        if str(_header(headers, REQUESTS_REMAINING) or "").strip() == "0":
            reset = parse_duration(_header(headers, REQUESTS_RESET))
            if reset is not None:
                self._block(now + reset)

        if status == 429 and not budget_hit:
            self.throttled_429 += 1
            self.cap = max(1, self.cap // 2)
            self._streak = 0
            self._prune(now)
            self._last_429 = now
            if self._ok:  # the server accepted this many in the window, then refused: take that as its limit
                n_ok = len(self._ok)
                self.requests_limit_inferred = min(self.requests_limit_inferred or n_ok, n_ok)
            retry_after = parse_duration(headers.get("retry-after"))
            if retry_after is not None:
                self._block(now + min(retry_after, retry_after_cap_s))
            elif self.request_limit() and self._starts:
                self._block(self._starts[0] + self.window_s + self._margin)
            else:
                self._block(now + fallback_backoff_s)
        elif 200 <= status < 300:
            self._ok.append(now)
            self._streak += 1
            if self._streak >= self.cap and self.cap < self.ceiling:
                self.cap += 1
                self._streak = 0

    def snapshot(self) -> dict:
        return {
            "parallel_cap": self.cap,
            "parallel_limit_header": self.parallel_limit_header,
            "requests_limit_header": self.requests_limit_header,
            "requests_limit_inferred": self.requests_limit_inferred,
            "window_s": self.window_s,
            "throttled_429": self.throttled_429,
            "waits": self.waits,
            "wait_s_total": round(self.wait_s_total, 3),
        }
