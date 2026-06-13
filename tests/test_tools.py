"""Tests for the typed EDGAR tools.

All EDGAR HTTP is mocked with respx against the documented endpoint URLs — no
live network. Covers ticker/CIK resolution, input validation, observation
parsing and provenance, exact-duplicate dedup (while keeping restated values),
unit filtering, the result-size cap, and 404 -> ConceptNotFoundError mapping.
"""

import httpx
import pytest
import respx

from edgar_mcp.client import (
    EdgarClient,
    company_concept_url,
    company_tickers_url,
)
from edgar_mcp.models import FinancialConcept
from edgar_mcp.tools import (
    CompanyNotFoundError,
    ConceptNotFoundError,
    InvalidInputError,
    get_financial_concept,
    resolve_cik,
)

UA = "EDGAR-MCP-Test test@example.com"


class NoWaitLimiter:
    """Rate limiter stub that never blocks."""

    async def acquire(self) -> None:
        return None


def make_client() -> EdgarClient:
    return EdgarClient(user_agent=UA, rate_limiter=NoWaitLimiter())


TICKERS_JSON = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "Berkshire Hathaway"},
}

# Apple-like Revenues series, trimmed, with deliberate duplicates/restatement.
CONCEPT_JSON = {
    "cik": 320193,
    "taxonomy": "us-gaap",
    "tag": "Revenues",
    "label": "Revenues",
    "description": "Amount of revenue recognized from goods sold or services rendered.",
    "entityName": "Apple Inc.",
    "units": {
        "USD": [
            {
                "start": "2007-09-30",
                "end": "2008-09-27",
                "val": 32479000000,
                "accn": "0001193125-09-153165",
                "fy": 2009,
                "fp": "FY",
                "form": "10-K",
                "filed": "2009-10-27",
            },
            {
                "start": "2008-09-28",
                "end": "2009-09-26",
                "val": 42905000000,
                "accn": "0001193125-09-214859",
                "fy": 2009,
                "fp": "FY",
                "form": "10-K",
                "filed": "2009-10-27",
                "frame": "CY2009",
            },
            # Exact duplicate of the prior point -> should be deduped away.
            {
                "start": "2008-09-28",
                "end": "2009-09-26",
                "val": 42905000000,
                "accn": "0001193125-09-214859",
                "fy": 2009,
                "fp": "FY",
                "form": "10-K",
                "filed": "2009-10-27",
                "frame": "CY2009",
            },
            # Restated value for the SAME period from a later filing -> keep both.
            {
                "start": "2008-09-28",
                "end": "2009-09-26",
                "val": 42910000000,
                "accn": "0001193125-10-999999",
                "fy": 2010,
                "fp": "FY",
                "form": "10-K/A",
                "filed": "2010-10-27",
            },
        ]
    },
}


# --- resolve_cik ---------------------------------------------------------------


async def test_resolve_cik_passthrough_for_numeric_cik() -> None:
    # A bare CIK must not trigger a ticker-map fetch.
    async with make_client() as client:
        assert await resolve_cik(client, "320193") == "0000320193"
        assert await resolve_cik(client, "0000320193") == "0000320193"
        assert await resolve_cik(client, "CIK0000320193") == "0000320193"


@respx.mock
async def test_resolve_cik_from_ticker() -> None:
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    async with make_client() as client:
        assert await resolve_cik(client, "aapl") == "0000320193"
        assert await resolve_cik(client, "BRK-B") == "0001067983"


@respx.mock
async def test_resolve_cik_unknown_ticker_raises() -> None:
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    async with make_client() as client:
        with pytest.raises(CompanyNotFoundError):
            await resolve_cik(client, "NOPE")


async def test_resolve_cik_rejects_garbage() -> None:
    async with make_client() as client:
        for bad in ["", "  ", "a b", "@@@", "TOOLONGTICKERVALUE"]:
            with pytest.raises(InvalidInputError):
                await resolve_cik(client, bad)


# --- get_financial_concept: validation -----------------------------------------


async def test_concept_input_validation() -> None:
    async with make_client() as client:
        with pytest.raises(InvalidInputError):
            await get_financial_concept(client, "AAPL", "net income")  # space
        with pytest.raises(InvalidInputError):
            await get_financial_concept(client, "AAPL", "Revenues.X")  # dot
        with pytest.raises(InvalidInputError):
            await get_financial_concept(client, "AAPL", "Revenues", taxonomy="US GAAP")
        with pytest.raises(InvalidInputError):
            await get_financial_concept(client, "AAPL", "Revenues", limit=0)


# --- get_financial_concept: parsing & provenance -------------------------------


@respx.mock
async def test_concept_parses_with_provenance() -> None:
    url = company_concept_url(320193, "Revenues")
    respx.get(url).mock(return_value=httpx.Response(200, json=CONCEPT_JSON))
    async with make_client() as client:
        result = await get_financial_concept(client, "320193", "Revenues")

    assert isinstance(result, FinancialConcept)
    assert result.cik == "0000320193"
    assert result.entity_name == "Apple Inc."
    assert result.concept == "Revenues"
    assert result.units == ["USD"]
    assert result.source_url == url

    # Most-recent-first ordering by period end, then filed date.
    first = result.observations[0]
    assert str(first.end) == "2009-09-26"
    assert first.unit == "USD"
    assert first.tag == "Revenues"
    assert first.accession  # provenance present on every value
    assert first.form in {"10-K", "10-K/A"}
    assert first.source_url == url
    assert str(first.filed)  # ISO date parsed


@respx.mock
async def test_concept_dedups_exact_but_keeps_restatement() -> None:
    url = company_concept_url(320193, "Revenues")
    respx.get(url).mock(return_value=httpx.Response(200, json=CONCEPT_JSON))
    async with make_client() as client:
        result = await get_financial_concept(client, "320193", "Revenues")

    # 4 raw points: one exact dup removed -> 3 distinct observations.
    assert result.total_observations == 3
    assert result.returned_observations == 3

    # The same period (end 2009-09-26) keeps BOTH the original and restated value.
    same_period = [o for o in result.observations if str(o.end) == "2009-09-26"]
    assert {o.value for o in same_period} == {42905000000.0, 42910000000.0}


@respx.mock
async def test_concept_limit_caps_and_reports_total() -> None:
    url = company_concept_url(320193, "Revenues")
    respx.get(url).mock(return_value=httpx.Response(200, json=CONCEPT_JSON))
    async with make_client() as client:
        result = await get_financial_concept(client, "320193", "Revenues", limit=1)

    assert result.returned_observations == 1
    assert result.total_observations == 3  # full distinct count still reported
    assert str(result.observations[0].end) == "2009-09-26"  # most recent kept


# --- get_financial_concept: units ----------------------------------------------


@respx.mock
async def test_concept_exposes_and_filters_units() -> None:
    url = company_concept_url(320193, "EarningsPerShareDiluted")
    multi_unit = {
        "cik": 320193,
        "taxonomy": "us-gaap",
        "tag": "EarningsPerShareDiluted",
        "entityName": "Apple Inc.",
        "units": {
            "USD/shares": [
                {
                    "start": "2008-09-28",
                    "end": "2009-09-26",
                    "val": 2.78,
                    "accn": "0001193125-09-214859",
                    "fy": 2009,
                    "fp": "FY",
                    "form": "10-K",
                    "filed": "2009-10-27",
                }
            ],
            "pure": [
                {
                    "end": "2009-09-26",
                    "val": 1,
                    "accn": "0001193125-09-214859",
                    "fy": 2009,
                    "fp": "FY",
                    "form": "10-K",
                    "filed": "2009-10-27",
                }
            ],
        },
    }
    respx.get(url).mock(return_value=httpx.Response(200, json=multi_unit))
    async with make_client() as client:
        both = await get_financial_concept(client, "320193", "EarningsPerShareDiluted")
        filtered = await get_financial_concept(
            client, "320193", "EarningsPerShareDiluted", unit="USD/shares"
        )

    assert both.units == ["USD/shares", "pure"] or both.units == ["pure", "USD/shares"]
    assert {o.unit for o in both.observations} == {"USD/shares", "pure"}
    assert {o.unit for o in filtered.observations} == {"USD/shares"}


@respx.mock
async def test_concept_unknown_unit_raises() -> None:
    url = company_concept_url(320193, "Revenues")
    respx.get(url).mock(return_value=httpx.Response(200, json=CONCEPT_JSON))
    async with make_client() as client:
        with pytest.raises(InvalidInputError):
            await get_financial_concept(client, "320193", "Revenues", unit="EUR")


# --- get_financial_concept: not-found mapping ----------------------------------


@respx.mock
async def test_concept_404_maps_to_concept_not_found() -> None:
    url = company_concept_url(320193, "MadeUpConcept")
    respx.get(url).mock(return_value=httpx.Response(404))
    async with make_client() as client:
        with pytest.raises(ConceptNotFoundError):
            await get_financial_concept(client, "320193", "MadeUpConcept")
