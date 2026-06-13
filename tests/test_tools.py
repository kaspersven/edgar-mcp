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
    company_facts_url,
    company_tickers_url,
    submissions_url,
)
from edgar_mcp.models import (
    Company,
    CompanyFacts,
    ConceptList,
    FilingList,
    FinancialConcept,
)
from edgar_mcp.tools import (
    DEFAULT_KEY_CONCEPTS,
    MAX_CONCEPTS_LIMIT,
    MAX_FACTS_CONCEPTS,
    MAX_FILINGS_LIMIT,
    MAX_SEARCH_LEN,
    CompanyNotFoundError,
    ConceptNotFoundError,
    InvalidInputError,
    get_company_facts,
    get_financial_concept,
    list_concepts,
    list_filings,
    resolve_cik,
    resolve_company,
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


# --- resolve_company -----------------------------------------------------------

# A trimmed submissions payload, shaped like SEC's CIK{cik10}.json. Carries
# extra keys (addresses, filings, …) the tool must ignore, plus blank/extra
# tickers to exercise list cleaning.
SUBMISSIONS_JSON = {
    "cik": "320193",
    "entityType": "operating",
    "sic": "3571",
    "sicDescription": "Electronic Computers",
    "name": "Apple Inc.",
    "tickers": ["AAPL", "", "  "],
    "exchanges": ["Nasdaq"],
    "fiscalYearEnd": "0928",
    "stateOfIncorporation": "CA",
    "addresses": {"business": {"city": "Cupertino"}},
    "filings": {"recent": {"form": ["10-K"]}},
}


@respx.mock
async def test_resolve_company_parses_submissions() -> None:
    url = submissions_url("0000320193")
    respx.get(url).mock(return_value=httpx.Response(200, json=SUBMISSIONS_JSON))
    async with make_client() as client:
        result = await resolve_company(client, "320193")

    assert isinstance(result, Company)
    assert result.cik == "0000320193"
    assert result.name == "Apple Inc."
    assert result.sic == "3571"
    assert result.sic_description == "Electronic Computers"
    assert result.exchanges == ["Nasdaq"]
    assert result.entity_type == "operating"
    # Blank tickers are dropped, real ones kept.
    assert result.tickers == ["AAPL"]
    # Fiscal year end surfaced raw and normalized.
    assert result.fiscal_year_end == "0928"
    assert result.fiscal_year_end_month_day == "09-28"
    assert result.source_url == url


@respx.mock
async def test_resolve_company_from_ticker() -> None:
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    url = submissions_url("0000320193")
    respx.get(url).mock(return_value=httpx.Response(200, json=SUBMISSIONS_JSON))
    async with make_client() as client:
        result = await resolve_company(client, "aapl")

    assert result.cik == "0000320193"
    assert result.name == "Apple Inc."
    assert result.source_url == url


@respx.mock
async def test_resolve_company_handles_missing_and_bad_fields() -> None:
    # Sparse payload: missing name/sic/exchanges, fiscalYearEnd not MMDD.
    sparse = {"cik": "1750", "fiscalYearEnd": "bogus"}
    url = submissions_url("0000001750")
    respx.get(url).mock(return_value=httpx.Response(200, json=sparse))
    async with make_client() as client:
        result = await resolve_company(client, "1750")

    assert result.cik == "0000001750"
    assert result.name is None
    assert result.sic is None
    assert result.sic_description is None
    assert result.tickers == []
    assert result.exchanges == []
    # Unparseable fiscal-year-end: raw preserved, normalized form is None.
    assert result.fiscal_year_end == "bogus"
    assert result.fiscal_year_end_month_day is None
    assert result.source_url == url


@respx.mock
async def test_resolve_company_unknown_ticker_raises() -> None:
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    async with make_client() as client:
        with pytest.raises(CompanyNotFoundError):
            await resolve_company(client, "NOPE")


async def test_resolve_company_rejects_garbage() -> None:
    async with make_client() as client:
        with pytest.raises(InvalidInputError):
            await resolve_company(client, "a b")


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


# --- get_company_facts ----------------------------------------------------------

# A trimmed companyfacts payload: Revenues (with a dup + restatement) and Assets
# under us-gaap, plus a non-key dei concept that must be ignored by the default set.
FACTS_JSON = {
    "cik": 320193,
    "entityName": "Apple Inc.",
    "facts": {
        "us-gaap": {
            "Revenues": {
                "label": "Revenues",
                "description": "Amount of revenue recognized.",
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
                        },
                        # Exact duplicate -> deduped away.
                        {
                            "start": "2008-09-28",
                            "end": "2009-09-26",
                            "val": 42905000000,
                            "accn": "0001193125-09-214859",
                            "fy": 2009,
                            "fp": "FY",
                            "form": "10-K",
                            "filed": "2009-10-27",
                        },
                        # Restatement for the same period -> kept.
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
            },
            "Assets": {
                "label": "Assets",
                "units": {
                    "USD": [
                        {
                            "end": "2009-09-26",
                            "val": 53851000000,
                            "accn": "0001193125-09-214859",
                            "fy": 2009,
                            "fp": "FY",
                            "form": "10-K",
                            "filed": "2009-10-27",
                        }
                    ]
                },
            },
        },
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "label": "Shares Outstanding",
                "units": {
                    "shares": [
                        {
                            "end": "2009-10-16",
                            "val": 895816758,
                            "accn": "0001193125-09-214859",
                            "fy": 2009,
                            "fp": "FY",
                            "form": "10-K",
                            "filed": "2009-10-27",
                        }
                    ]
                },
            }
        },
    },
}


@respx.mock
async def test_facts_default_bundle_finds_known_reports_missing() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        result = await get_company_facts(client, "320193")

    assert isinstance(result, CompanyFacts)
    assert result.cik == "0000320193"
    assert result.entity_name == "Apple Inc."
    assert result.source_url == url
    assert result.requested_concepts == list(DEFAULT_KEY_CONCEPTS)

    found_names = {c.concept for c in result.concepts}
    assert found_names == {"Revenues", "Assets"}
    # Default key concepts not reported by this company are surfaced as missing.
    assert "NetIncomeLoss" in result.missing_concepts
    assert "Revenues" not in result.missing_concepts

    # Provenance shares the single companyfacts source URL.
    revenues = next(c for c in result.concepts if c.concept == "Revenues")
    assert revenues.taxonomy == "us-gaap"
    assert all(o.source_url == url for o in revenues.observations)
    assert all(o.accession and o.tag == "Revenues" for o in revenues.observations)


@respx.mock
async def test_facts_dedups_and_caps_per_concept() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        full = await get_company_facts(client, "320193", ["Revenues"])
        capped = await get_company_facts(client, "320193", ["Revenues"], per_concept_limit=1)

    rev_full = next(c for c in full.concepts if c.concept == "Revenues")
    # 4 raw points: one exact dup removed -> 3 distinct (restatement kept).
    assert rev_full.total_observations == 3
    assert rev_full.returned_observations == 3
    same_period = [o for o in rev_full.observations if str(o.end) == "2009-09-26"]
    assert {o.value for o in same_period} == {42905000000.0, 42910000000.0}

    rev_capped = next(c for c in capped.concepts if c.concept == "Revenues")
    assert rev_capped.returned_observations == 1
    assert rev_capped.total_observations == 3  # full distinct count still reported
    assert str(rev_capped.observations[0].end) == "2009-09-26"  # most recent kept


@respx.mock
async def test_facts_explicit_concepts_and_missing() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        result = await get_company_facts(client, "320193", ["Assets", "MadeUpThing"])

    assert {c.concept for c in result.concepts} == {"Assets"}
    assert result.missing_concepts == ["MadeUpThing"]


@respx.mock
async def test_facts_surfaces_same_concept_across_taxonomies() -> None:
    # The same tag reported under two taxonomies yields one entry per taxonomy.
    multi = {
        "cik": 320193,
        "entityName": "Apple Inc.",
        "facts": {
            "us-gaap": {
                "Assets": {
                    "units": {
                        "USD": [
                            {
                                "end": "2009-09-26",
                                "val": 1,
                                "accn": "a-1",
                                "fy": 2009,
                                "fp": "FY",
                                "form": "10-K",
                                "filed": "2009-10-27",
                            }
                        ]
                    }
                }
            },
            "ifrs-full": {
                "Assets": {
                    "units": {
                        "USD": [
                            {
                                "end": "2009-09-26",
                                "val": 2,
                                "accn": "a-2",
                                "fy": 2009,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2009-10-27",
                            }
                        ]
                    }
                }
            },
        },
    }
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=multi))
    async with make_client() as client:
        result = await get_company_facts(client, "320193", ["Assets"])

    taxonomies = sorted(c.taxonomy for c in result.concepts)
    assert taxonomies == ["ifrs-full", "us-gaap"]
    assert result.missing_concepts == []


async def test_facts_input_validation() -> None:
    async with make_client() as client:
        with pytest.raises(InvalidInputError):
            await get_company_facts(client, "AAPL", ["net income"])  # space
        with pytest.raises(InvalidInputError):
            await get_company_facts(client, "AAPL", [])  # empty explicit list
        with pytest.raises(InvalidInputError):
            await get_company_facts(client, "AAPL", ["Assets"], per_concept_limit=0)
        with pytest.raises(InvalidInputError):
            await get_company_facts(
                client, "AAPL", [f"Concept{i}" for i in range(MAX_FACTS_CONCEPTS + 1)]
            )


# --- list_concepts ---------------------------------------------------------------
#
# Reuses FACTS_JSON: us-gaap Revenues (3 distinct obs after dedup), us-gaap Assets
# (1), and dei EntityCommonStockSharesOutstanding (1) — 3 concepts in two taxonomies.


@respx.mock
async def test_concepts_lists_with_counts_units_and_order() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        result = await list_concepts(client, "320193")

    assert isinstance(result, ConceptList)
    assert result.cik == "0000320193"
    assert result.entity_name == "Apple Inc."
    assert result.source_url == url
    assert result.taxonomy is None and result.search is None
    assert result.total_concepts == 3
    assert result.returned_concepts == 3
    assert result.truncated is False

    # Most-reported-first; ties (count 1) broken by taxonomy then tag: dei < us-gaap.
    assert [(c.taxonomy, c.concept, c.observation_count) for c in result.concepts] == [
        ("us-gaap", "Revenues", 3),
        ("dei", "EntityCommonStockSharesOutstanding", 1),
        ("us-gaap", "Assets", 1),
    ]
    revenues = result.concepts[0]
    assert revenues.label == "Revenues"
    assert revenues.units == ["USD"]


@respx.mock
async def test_concepts_taxonomy_filter_normalized() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        # Upper-case filter is normalized; the dei concept is excluded.
        result = await list_concepts(client, "320193", taxonomy="US-GAAP")

    assert result.taxonomy == "us-gaap"
    assert {c.concept for c in result.concepts} == {"Revenues", "Assets"}
    assert all(c.taxonomy == "us-gaap" for c in result.concepts)
    assert result.total_concepts == 2


@respx.mock
async def test_concepts_search_matches_tag_and_label() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        # Case-insensitive match on the tag name.
        by_tag = await list_concepts(client, "320193", search="REVENUE")
        # Match on the human label ("Shares Outstanding"), not the tag.
        by_label = await list_concepts(client, "320193", search="shares")

    assert by_tag.search == "revenue"
    assert [c.concept for c in by_tag.concepts] == ["Revenues"]
    assert [c.concept for c in by_label.concepts] == ["EntityCommonStockSharesOutstanding"]


@respx.mock
async def test_concepts_limit_caps_and_flags_truncated() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        result = await list_concepts(client, "320193", limit=1)

    assert result.returned_concepts == 1
    assert result.total_concepts == 3
    assert result.truncated is True
    # The single returned concept is the most-reported one.
    assert result.concepts[0].concept == "Revenues"


@respx.mock
async def test_concepts_limit_clamped_to_max() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FACTS_JSON))
    async with make_client() as client:
        result = await list_concepts(client, "320193", limit=MAX_CONCEPTS_LIMIT + 50)

    assert result.returned_concepts == 3
    assert result.truncated is False


@respx.mock
async def test_concepts_handles_missing_facts() -> None:
    url = company_facts_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json={"entityName": "Apple Inc."}))
    async with make_client() as client:
        result = await list_concepts(client, "320193")

    assert result.concepts == []
    assert result.total_concepts == 0
    assert result.truncated is False


async def test_concepts_input_validation() -> None:
    async with make_client() as client:
        with pytest.raises(InvalidInputError):
            await list_concepts(client, "AAPL", taxonomy="us gaap")  # space
        with pytest.raises(InvalidInputError):
            await list_concepts(client, "AAPL", search="x" * (MAX_SEARCH_LEN + 1))
        with pytest.raises(InvalidInputError):
            await list_concepts(client, "AAPL", limit=0)


# --- list_filings ---------------------------------------------------------------

# A trimmed submissions payload: filings.recent holds parallel arrays, already
# most-recent-first. Mixes form types and includes one row with an empty
# reportDate (must parse to None) so optional-date handling is exercised.
FILINGS_SUBMISSIONS_JSON = {
    "cik": 320193,
    "name": "Apple Inc.",
    "filings": {
        "recent": {
            "accessionNumber": [
                "0000320193-23-000106",
                "0000320193-23-000077",
                "0000320193-22-000108",
            ],
            "filingDate": ["2023-11-03", "2023-08-04", "2022-10-28"],
            "reportDate": ["2023-09-30", "2023-07-01", ""],
            "form": ["10-K", "10-Q", "10-K"],
            "primaryDocument": ["aapl-20230930.htm", "aapl-20230701.htm", "aapl-20220924.htm"],
            "primaryDocDescription": ["10-K", "10-Q", "10-K"],
        },
        "files": [],
    },
}


@respx.mock
async def test_list_filings_parses_with_provenance_and_urls() -> None:
    url = submissions_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FILINGS_SUBMISSIONS_JSON))
    async with make_client() as client:
        result = await list_filings(client, "320193")

    assert isinstance(result, FilingList)
    assert result.cik == "0000320193"
    assert result.entity_name == "Apple Inc."
    assert result.form_type is None
    assert result.source_url == url
    assert result.total_filings == 3
    assert result.returned_filings == 3
    # filings.files is empty here, so the recent window is the whole history.
    assert result.more_available is False

    # Order preserved (most-recent-first as SEC returns it).
    first = result.filings[0]
    assert first.form == "10-K"
    assert str(first.filing_date) == "2023-11-03"
    assert str(first.report_date) == "2023-09-30"
    assert first.accession == "0000320193-23-000106"
    # Archive URLs use the unpadded integer CIK and the de-dashed accession.
    assert first.url == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/"
        "0000320193-23-000106-index.htm"
    )
    assert first.document_url == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019323000106/aapl-20230930.htm"
    )

    # Empty reportDate parses to None rather than raising.
    last = result.filings[-1]
    assert last.report_date is None


@respx.mock
async def test_list_filings_form_filter_case_insensitive() -> None:
    url = submissions_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FILINGS_SUBMISSIONS_JSON))
    async with make_client() as client:
        result = await list_filings(client, "320193", form_type="10-k")

    assert result.form_type == "10-k"
    assert {f.form for f in result.filings} == {"10-K"}
    assert result.total_filings == 2  # two 10-Ks match, the 10-Q is excluded
    assert result.returned_filings == 2


@respx.mock
async def test_list_filings_limit_caps_and_reports_total() -> None:
    url = submissions_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FILINGS_SUBMISSIONS_JSON))
    async with make_client() as client:
        result = await list_filings(client, "320193", limit=1)

    assert result.returned_filings == 1
    assert result.total_filings == 3  # full matching count still reported
    assert result.filings[0].accession == "0000320193-23-000106"  # most recent kept


@respx.mock
async def test_list_filings_limit_clamped_to_max() -> None:
    url = submissions_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=FILINGS_SUBMISSIONS_JSON))
    async with make_client() as client:
        # A limit above the hard cap is clamped, never rejected.
        result = await list_filings(client, "320193", limit=MAX_FILINGS_LIMIT + 1000)

    assert result.returned_filings == 3  # only three exist


async def test_list_filings_input_validation() -> None:
    async with make_client() as client:
        with pytest.raises(InvalidInputError):
            await list_filings(client, "320193", form_type="10-K; DROP")  # illegal chars
        with pytest.raises(InvalidInputError):
            await list_filings(client, "320193", form_type="   ")  # blank
        with pytest.raises(InvalidInputError):
            await list_filings(client, "320193", limit=0)  # below 1


@respx.mock
async def test_list_filings_handles_missing_recent() -> None:
    # A submissions payload with no recent filings yields an empty, valid result.
    url = submissions_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json={"cik": 320193, "name": "X"}))
    async with make_client() as client:
        result = await list_filings(client, "320193")

    assert result.filings == []
    assert result.total_filings == 0
    assert result.returned_filings == 0
    assert result.more_available is False


@respx.mock
async def test_list_filings_flags_more_available_when_files_present() -> None:
    # A non-empty filings.files means older filings exist beyond the recent
    # window; the tool flags the partiality rather than silently dropping them.
    payload = {
        "cik": 320193,
        "name": "Apple Inc.",
        "filings": {
            "recent": FILINGS_SUBMISSIONS_JSON["filings"]["recent"],
            "files": [{"name": "CIK0000320193-submissions-001.json", "filingCount": 1000}],
        },
    }
    url = submissions_url(320193)
    respx.get(url).mock(return_value=httpx.Response(200, json=payload))
    async with make_client() as client:
        result = await list_filings(client, "320193")

    assert result.more_available is True
    assert result.returned_filings == 3  # still only the recent window is returned
