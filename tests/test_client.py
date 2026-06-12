"""Tests for the EDGAR HTTP layer.

All EDGAR HTTP is mocked with respx — no live network. Covers User-Agent
enforcement, response caching, client-side rate limiting, exponential backoff on
429/403, error handling, and endpoint URL construction.
"""

import httpx
import pytest
import respx

from edgar_mcp.client import (
    EdgarClient,
    EdgarHTTPError,
    MissingUserAgentError,
    RateLimiter,
    company_concept_url,
    company_facts_url,
    company_tickers_url,
    pad_cik,
    submissions_url,
)

UA = "EDGAR-MCP-Test test@example.com"
TICKERS_URL = company_tickers_url()


class FakeClock:
    """Monotonic clock whose ``sleep`` advances virtual time — no real waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


class RecordingSleep:
    """Async sleep that records requested durations without waiting."""

    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class NoWaitLimiter:
    """Rate limiter stub that never blocks — isolates backoff-delay assertions."""

    async def acquire(self) -> None:
        return None


# --- URL builders & CIK padding ------------------------------------------------


def test_pad_cik_accepts_int_and_str() -> None:
    assert pad_cik(320193) == "0000320193"
    assert pad_cik("320193") == "0000320193"
    assert pad_cik("0000320193") == "0000320193"


def test_endpoint_urls() -> None:
    assert company_tickers_url() == "https://www.sec.gov/files/company_tickers.json"
    assert submissions_url(320193) == "https://data.sec.gov/submissions/CIK0000320193.json"
    assert company_facts_url(320193) == (
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"
    )
    assert company_concept_url(320193, "Revenues") == (
        "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/Revenues.json"
    )


# --- User-Agent enforcement ----------------------------------------------------


def test_missing_user_agent_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EDGAR_USER_AGENT", raising=False)
    with pytest.raises(MissingUserAgentError):
        EdgarClient()


def test_blank_user_agent_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGAR_USER_AGENT", "   ")
    with pytest.raises(MissingUserAgentError):
        EdgarClient()


def test_user_agent_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EDGAR_USER_AGENT", UA)
    client = EdgarClient()
    assert client.user_agent == UA


@respx.mock
async def test_user_agent_header_sent() -> None:
    route = respx.get(TICKERS_URL).mock(return_value=httpx.Response(200, json={"ok": True}))
    async with EdgarClient(user_agent=UA) as client:
        await client.get_json(TICKERS_URL)
    assert route.calls.last.request.headers["user-agent"] == UA


# --- Caching -------------------------------------------------------------------


@respx.mock
async def test_caches_responses() -> None:
    route = respx.get(TICKERS_URL).mock(return_value=httpx.Response(200, json={"v": 1}))
    async with EdgarClient(user_agent=UA) as client:
        first = await client.get_json(TICKERS_URL)
        second = await client.get_json(TICKERS_URL)
    assert first == second == {"v": 1}
    assert route.call_count == 1


@respx.mock
async def test_cache_bypass_refetches() -> None:
    route = respx.get(TICKERS_URL).mock(return_value=httpx.Response(200, json={"v": 1}))
    async with EdgarClient(user_agent=UA) as client:
        await client.get_json(TICKERS_URL, use_cache=False)
        await client.get_json(TICKERS_URL, use_cache=False)
    assert route.call_count == 2


@respx.mock
async def test_cache_hit_skips_rate_limiter() -> None:
    respx.get(TICKERS_URL).mock(return_value=httpx.Response(200, json={"v": 1}))
    clock = FakeClock()
    limiter = RateLimiter(max_requests_per_second=10, clock=clock, sleep=clock.sleep)
    async with EdgarClient(user_agent=UA, rate_limiter=limiter) as client:
        await client.get_json(TICKERS_URL)
        await client.get_json(TICKERS_URL)  # served from cache
    assert clock.now == 0.0  # second call never touched the limiter


# --- Rate limiting -------------------------------------------------------------


@respx.mock
async def test_rate_limiter_spaces_requests() -> None:
    respx.get(TICKERS_URL).mock(return_value=httpx.Response(200, json={"v": 1}))
    clock = FakeClock()
    limiter = RateLimiter(max_requests_per_second=10, clock=clock, sleep=clock.sleep)
    async with EdgarClient(user_agent=UA, rate_limiter=limiter) as client:
        for _ in range(3):
            await client.get_json(TICKERS_URL, use_cache=False)
    # First request is free; each subsequent waits the 0.1s min-interval.
    assert clock.now == pytest.approx(0.2)


async def test_rate_limiter_no_wait_when_spaced() -> None:
    clock = FakeClock()
    limiter = RateLimiter(max_requests_per_second=10, clock=clock, sleep=clock.sleep)
    await limiter.acquire()
    clock.now += 1.0  # caller idled past the interval
    await limiter.acquire()
    assert clock.now == 1.0  # no extra sleep injected


# --- Backoff & errors ----------------------------------------------------------


@respx.mock
async def test_backoff_retries_on_429() -> None:
    route = respx.get(TICKERS_URL).mock(
        side_effect=[
            httpx.Response(429),
            httpx.Response(429),
            httpx.Response(200, json={"v": "ok"}),
        ]
    )
    sleep = RecordingSleep()
    async with EdgarClient(
        user_agent=UA, sleep=sleep, rate_limiter=NoWaitLimiter(), backoff_base=1.0
    ) as client:
        data = await client.get_json(TICKERS_URL)
    assert data == {"v": "ok"}
    assert route.call_count == 3
    assert sleep.calls == [1.0, 2.0]  # exponential


@respx.mock
async def test_backoff_retries_on_403() -> None:
    route = respx.get(TICKERS_URL).mock(
        side_effect=[httpx.Response(403), httpx.Response(200, json={"v": "ok"})]
    )
    sleep = RecordingSleep()
    async with EdgarClient(
        user_agent=UA, sleep=sleep, rate_limiter=NoWaitLimiter(), backoff_base=1.0
    ) as client:
        data = await client.get_json(TICKERS_URL)
    assert data == {"v": "ok"}
    assert route.call_count == 2


@respx.mock
async def test_backoff_is_capped() -> None:
    respx.get(TICKERS_URL).mock(
        side_effect=[httpx.Response(429)] * 4 + [httpx.Response(200, json={})]
    )
    sleep = RecordingSleep()
    async with EdgarClient(
        user_agent=UA,
        sleep=sleep,
        rate_limiter=NoWaitLimiter(),
        backoff_base=1.0,
        backoff_cap=2.0,
    ) as client:
        await client.get_json(TICKERS_URL)
    assert sleep.calls == [1.0, 2.0, 2.0, 2.0]  # 4.0 and 8.0 clamped to the 2.0 cap


@respx.mock
async def test_raises_after_max_retries() -> None:
    route = respx.get(TICKERS_URL).mock(return_value=httpx.Response(429))
    sleep = RecordingSleep()
    async with EdgarClient(
        user_agent=UA, sleep=sleep, rate_limiter=NoWaitLimiter(), max_retries=2
    ) as client:
        with pytest.raises(EdgarHTTPError) as exc:
            await client.get_json(TICKERS_URL)
    assert exc.value.status_code == 429
    assert route.call_count == 3  # initial try + 2 retries


@respx.mock
async def test_non_retryable_status_raises_immediately() -> None:
    route = respx.get(TICKERS_URL).mock(return_value=httpx.Response(404))
    async with EdgarClient(user_agent=UA, rate_limiter=NoWaitLimiter()) as client:
        with pytest.raises(EdgarHTTPError) as exc:
            await client.get_json(TICKERS_URL)
    assert exc.value.status_code == 404
    assert route.call_count == 1  # not retried


# --- Endpoint helpers ----------------------------------------------------------


@respx.mock
async def test_fetch_helpers_hit_documented_urls() -> None:
    submissions = respx.get(submissions_url(320193)).mock(
        return_value=httpx.Response(200, json={"name": "Apple"})
    )
    facts = respx.get(company_facts_url(320193)).mock(
        return_value=httpx.Response(200, json={"facts": {}})
    )
    concept = respx.get(company_concept_url(320193, "Revenues")).mock(
        return_value=httpx.Response(200, json={"units": {}})
    )
    async with EdgarClient(user_agent=UA, rate_limiter=NoWaitLimiter()) as client:
        assert await client.fetch_submissions(320193) == {"name": "Apple"}
        assert await client.fetch_company_facts(320193) == {"facts": {}}
        assert await client.fetch_company_concept(320193, "Revenues") == {"units": {}}
    assert submissions.called and facts.called and concept.called
