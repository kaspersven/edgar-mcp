"""HTTP layer for SEC EDGAR.

Owns the non-negotiable EDGAR access rules so the tool layer never has to think
about them:

- A descriptive ``User-Agent`` (from the ``EDGAR_USER_AGENT`` env var or an
  explicit argument) on every request — missing it means SEC blocks us.
- Client-side rate limiting to stay within SEC's 10 requests/second ceiling.
- Exponential backoff on ``429``/``403`` throttling responses.
- In-memory response caching for the ticker map, submissions, and XBRL facts.

The clock and sleep are injectable so the rate limiter and backoff are testable
without real wall-clock delay.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from types import TracebackType

import httpx

# --- Endpoints -----------------------------------------------------------------

SEC_HOST = "https://www.sec.gov"
DATA_HOST = "https://data.sec.gov"
DEFAULT_TAXONOMY = "us-gaap"


def pad_cik(cik: int | str) -> str:
    """Zero-pad a CIK to the 10-digit form SEC's data endpoints require."""
    return f"{int(cik):010d}"


def company_tickers_url() -> str:
    """URL for the ticker -> CIK map."""
    return f"{SEC_HOST}/files/company_tickers.json"


def submissions_url(cik: int | str) -> str:
    """URL for a company's submissions (filing history)."""
    return f"{DATA_HOST}/submissions/CIK{pad_cik(cik)}.json"


def company_concept_url(cik: int | str, concept: str, taxonomy: str = DEFAULT_TAXONOMY) -> str:
    """URL for a single XBRL concept time series."""
    return f"{DATA_HOST}/api/xbrl/companyconcept/CIK{pad_cik(cik)}/{taxonomy}/{concept}.json"


def company_facts_url(cik: int | str) -> str:
    """URL for a company's bundled XBRL facts."""
    return f"{DATA_HOST}/api/xbrl/companyfacts/CIK{pad_cik(cik)}.json"


def _accession_nodash(accession: str) -> str:
    """Strip the dashes from an accession number for use in archive paths."""
    return accession.replace("-", "")


def filing_index_url(cik: int | str, accession: str) -> str:
    """URL for a filing's index page in EDGAR's archive.

    Archive paths use the CIK as an unpadded integer and the accession number
    with its dashes removed.
    """
    return (
        f"{SEC_HOST}/Archives/edgar/data/{int(cik)}/"
        f"{_accession_nodash(accession)}/{accession}-index.htm"
    )


def filing_document_url(cik: int | str, accession: str, primary_document: str) -> str:
    """URL for a filing's primary document in EDGAR's archive."""
    return (
        f"{SEC_HOST}/Archives/edgar/data/{int(cik)}/"
        f"{_accession_nodash(accession)}/{primary_document}"
    )


# --- Errors --------------------------------------------------------------------


class EdgarError(Exception):
    """Base class for EDGAR client errors."""


class MissingUserAgentError(EdgarError):
    """Raised when no descriptive User-Agent is configured.

    SEC blocks requests without one, so we fail fast at construction rather than
    surprising the caller with a 403 mid-session.
    """


class EdgarHTTPError(EdgarError):
    """An EDGAR request failed with a non-success status.

    Raised for non-retryable statuses and after backoff retries are exhausted.
    """

    def __init__(self, status_code: int, url: str, message: str | None = None) -> None:
        self.status_code = status_code
        self.url = url
        super().__init__(message or f"EDGAR request to {url} failed with HTTP {status_code}")


# --- Rate limiting -------------------------------------------------------------

AsyncSleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


class RateLimiter:
    """Enforce a maximum request rate via a minimum interval between requests.

    Lock-guarded so concurrent callers are serialized onto the rate schedule
    rather than all firing at once.
    """

    def __init__(
        self,
        max_requests_per_second: float,
        *,
        clock: Clock = time.monotonic,
        sleep: AsyncSleep = asyncio.sleep,
    ) -> None:
        if max_requests_per_second <= 0:
            raise ValueError("max_requests_per_second must be positive")
        self._min_interval = 1.0 / max_requests_per_second
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0

    async def acquire(self) -> None:
        """Block until the caller is allowed to make its next request."""
        async with self._lock:
            now = self._clock()
            wait = self._next_allowed - now
            if wait > 0:
                await self._sleep(wait)
                now = self._clock()
            self._next_allowed = max(now, self._next_allowed) + self._min_interval


# --- Client --------------------------------------------------------------------

_RETRYABLE_STATUSES = frozenset({403, 429})


class EdgarClient:
    """Async HTTP client for SEC EDGAR with rate limiting, backoff, and caching.

    Exposes a ``get_json`` primitive plus typed ``fetch_*`` helpers for the four
    documented endpoints. Use as an async context manager, or call ``aclose``.
    """

    def __init__(
        self,
        *,
        user_agent: str | None = None,
        max_requests_per_second: float = 10.0,
        max_retries: int = 5,
        backoff_base: float = 1.0,
        backoff_cap: float = 30.0,
        sleep: AsyncSleep = asyncio.sleep,
        rate_limiter: RateLimiter | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
    ) -> None:
        ua = user_agent if user_agent is not None else os.getenv("EDGAR_USER_AGENT")
        if ua is None or not ua.strip():
            raise MissingUserAgentError(
                "Set the EDGAR_USER_AGENT env var to a descriptive value, e.g. "
                '"Your Name your-email@example.com". SEC blocks requests without one.'
            )
        self._user_agent = ua.strip()
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._sleep = sleep
        self._rate_limiter = rate_limiter or RateLimiter(max_requests_per_second)
        self._cache: dict[str, object] = {}
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(
            headers={"User-Agent": self._user_agent},
            timeout=timeout,
            follow_redirects=True,
        )

    @property
    def user_agent(self) -> str:
        """The descriptive User-Agent sent on every request."""
        return self._user_agent

    async def get_json(self, url: str, *, use_cache: bool = True) -> object:
        """Fetch ``url`` and return parsed JSON, applying cache, limits, backoff.

        Cache hits short-circuit before the rate limiter and network. Misses are
        rate-limited, retried with exponential backoff on 429/403, and cached.
        """
        if use_cache and url in self._cache:
            return self._cache[url]
        data = await self._request_with_retries(url)
        if use_cache:
            self._cache[url] = data
        return data

    async def _request_with_retries(self, url: str) -> object:
        attempt = 0
        while True:
            await self._rate_limiter.acquire()
            response = await self._http.get(url)
            status = response.status_code
            if status in _RETRYABLE_STATUSES:
                if attempt >= self._max_retries:
                    raise EdgarHTTPError(
                        status,
                        url,
                        f"EDGAR throttled request to {url} (HTTP {status}); "
                        f"giving up after {self._max_retries} retries.",
                    )
                delay = min(self._backoff_base * 2**attempt, self._backoff_cap)
                await self._sleep(delay)
                attempt += 1
                continue
            if status >= 400:
                raise EdgarHTTPError(status, url)
            return response.json()

    async def fetch_company_tickers(self) -> object:
        """Fetch the ticker -> CIK map."""
        return await self.get_json(company_tickers_url())

    async def fetch_submissions(self, cik: int | str) -> object:
        """Fetch a company's submissions (filing history)."""
        return await self.get_json(submissions_url(cik))

    async def fetch_company_concept(
        self, cik: int | str, concept: str, taxonomy: str = DEFAULT_TAXONOMY
    ) -> object:
        """Fetch a single XBRL concept time series for a company."""
        return await self.get_json(company_concept_url(cik, concept, taxonomy))

    async def fetch_company_facts(self, cik: int | str) -> object:
        """Fetch a company's bundled XBRL facts."""
        return await self.get_json(company_facts_url(cik))

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this instance owns it."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> EdgarClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()
