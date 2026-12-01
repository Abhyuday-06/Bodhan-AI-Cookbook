import asyncio
import time

import httpx
import pytest

from bodhan_mcp import costs
from bodhan_mcp.bodhan_api import TRANSLATE, BodhanAPI
from bodhan_mcp.ratelimit import ModelLimiter, parse_duration


@pytest.mark.parametrize(("text", "seconds"), [
    ("12", 12.0), ("1.5", 1.5), ("250ms", 0.25), ("6s", 6.0), ("1m30s", 90.0), ("6m0s", 360.0),
    ("", None), ("soon", None), ("5x", None), (None, None), ("-3", None),
])
def test_parse_duration(text, seconds):
    assert parse_duration(text) == (pytest.approx(seconds) if seconds is not None else None)


def _api(settings, fake) -> BodhanAPI:
    settings.rate_window_s = 0.5
    return BodhanAPI(settings, costs.Ledger(), httpx.MockTransport(fake.ahandler))


async def test_parallel_limit_header_caps_inflight(settings, fake):
    fake.parallel_limit, fake.latency_s = 2, 0.05
    api = _api(settings, fake)
    out = await asyncio.gather(*(api.translate(f"line {i}", "hi") for i in range(12)))
    assert all(r["translation"] for r in out)
    assert fake.rate_limited == 0 and fake.max_inflight <= 2
    assert api.rate_limit_stats()[TRANSLATE]["parallel_cap"] == 2


async def test_request_window_is_respected(settings, fake):
    fake.rpm_limit, fake.window_s = 5, 0.5
    api = _api(settings, fake)
    t0 = time.monotonic()
    out = await asyncio.gather(*(api.translate(f"line {i}", "hi") for i in range(12)))
    elapsed = time.monotonic() - t0
    assert all(r["translation"] for r in out)
    assert fake.rate_limited == 0
    assert elapsed >= 1.0  # 12 starts at 5 per 0.5 s need at least two full windows
    assert api.rate_limit_stats()[TRANSLATE]["requests_limit_header"] == 5


async def test_request_limit_is_inferred_when_no_headers(settings, fake):
    fake.rpm_limit, fake.window_s, fake.send_limit_headers = 5, 1.0, False
    api = _api(settings, fake)
    api.settings.rate_window_s = 1.0  # the inferred limit is forgotten 2 windows after the last 429
    out = await asyncio.gather(*(api.translate(f"line {i}", "hi") for i in range(8)))
    assert all(r["translation"] for r in out)
    stats = api.rate_limit_stats()[TRANSLATE]
    assert stats["requests_limit_inferred"] == 5 and stats["requests_limit_header"] is None
    assert fake.rate_limited <= settings.max_concurrency  # only the requests in flight when the limit was found


async def test_retry_after_on_429_is_honoured(settings, fake):
    fake.fail_next, fake.retry_after = [429], "0.04"
    api = _api(settings, fake)
    meter = costs.CallMeter()
    r = await api.translate("hello", "hi", meter=meter)
    assert r["translation"] and meter.retries == 1
    assert api.rate_limit_stats()[TRANSLATE]["throttled_429"] == 1


async def test_limiter_halves_cap_on_429_and_recovers():
    lim = ModelLimiter(max_parallel=4, window_s=60.0)
    assert lim.cap == 1  # probe first
    kw = {"budget_hit": False, "retry_after_cap_s": 1.0, "fallback_backoff_s": 0.0}
    lim.observe({"x-ratelimit-limit-parallel-requests": "4"}, 200, **kw)
    assert lim.cap == 4
    lim.observe({"retry-after": "0"}, 429, **kw)
    assert lim.cap == 2 and lim.throttled_429 == 1
    for _ in range(2):
        lim.observe({}, 200, **kw)
    assert lim.cap == 3
    for _ in range(3):
        lim.observe({}, 200, **kw)
    assert lim.cap == 4
    for _ in range(10):
        lim.observe({}, 200, **kw)
    assert lim.cap == 4  # never above the header's ceiling
    lim.observe({}, 429, budget_hit=True, retry_after_cap_s=1.0, fallback_backoff_s=0.0)
    assert lim.cap == 4 and lim.throttled_429 == 1  # an exhausted budget is not throttling


def test_limiter_reads_gateway_header_names():
    lim = ModelLimiter(max_parallel=4, window_s=60.0)
    lim.observe({"x-ratelimit-api_key-limit-max_parallel_requests": "2", "x-ratelimit-api_key-limit-requests": "120"}, 200,
                budget_hit=False, retry_after_cap_s=1.0, fallback_backoff_s=0.0)
    snap = lim.snapshot()
    assert snap["parallel_cap"] == 2 and snap["parallel_limit_header"] == 2 and snap["requests_limit_header"] == 120
