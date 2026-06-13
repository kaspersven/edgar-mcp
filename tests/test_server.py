"""Tests for the FastMCP server wiring.

The five tool functions are exercised through the registered FastMCP tools
(``mcp.call_tool``), not called directly, so this covers registration, the
hidden shared-client argument, and translation of tool/client errors into clean
MCP ToolErrors. All EDGAR HTTP is mocked with respx; the shared client is
replaced with a non-blocking test client so no rate-limited network is touched.
"""

import httpx
import pytest
import respx
from fastmcp.exceptions import ToolError as MCPToolError

from edgar_mcp import server
from edgar_mcp.client import (
    EdgarClient,
    MissingUserAgentError,
    company_concept_url,
    company_facts_url,
    company_tickers_url,
    submissions_url,
)

UA = "EDGAR-MCP-Test test@example.com"


class NoWaitLimiter:
    """Rate limiter stub that never blocks."""

    async def acquire(self) -> None:
        return None


@pytest.fixture
def shared_client(monkeypatch):
    """Install a non-blocking EdgarClient as the server's shared client."""
    client = EdgarClient(user_agent=UA, rate_limiter=NoWaitLimiter())
    monkeypatch.setattr(server, "_client", client)
    return client


TICKERS_JSON = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
}

SUBMISSIONS_JSON = {
    "cik": "320193",
    "name": "Apple Inc.",
    "sic": "3571",
    "sicDescription": "Electronic Computers",
    "tickers": ["AAPL"],
    "exchanges": ["Nasdaq"],
    "fiscalYearEnd": "0928",
    "entityType": "operating",
    "filings": {
        "recent": {
            "accessionNumber": ["0000320193-23-000106"],
            "form": ["10-K"],
            "filingDate": ["2023-11-03"],
            "reportDate": ["2023-09-30"],
            "primaryDocument": ["aapl-20230930.htm"],
            "primaryDocDescription": ["10-K"],
        },
        "files": [],
    },
}

CONCEPT_JSON = {
    "cik": 320193,
    "taxonomy": "us-gaap",
    "tag": "NetIncomeLoss",
    "label": "Net Income (Loss)",
    "entityName": "Apple Inc.",
    "units": {
        "USD": [
            {
                "start": "2022-09-25",
                "end": "2023-09-30",
                "val": 96995000000,
                "accn": "0000320193-23-000106",
                "fy": 2023,
                "fp": "FY",
                "form": "10-K",
                "filed": "2023-11-03",
            }
        ]
    },
}


FACTS_JSON = {
    "cik": 320193,
    "entityName": "Apple Inc.",
    "facts": {
        "us-gaap": {
            "NetIncomeLoss": {
                "label": "Net Income (Loss)",
                "units": {
                    "USD": [
                        {
                            "start": "2022-09-25",
                            "end": "2023-09-30",
                            "val": 96995000000,
                            "accn": "0000320193-23-000106",
                            "fy": 2023,
                            "fp": "FY",
                            "form": "10-K",
                            "filed": "2023-11-03",
                        }
                    ]
                },
            }
        }
    },
}


def test_all_tools_registered():
    """The server exposes exactly the five documented tools."""
    import asyncio

    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert names == {
        "resolve_company",
        "list_filings",
        "get_financial_concept",
        "get_company_facts",
        "list_concepts",
    }


async def test_tool_description_comes_from_tool_docstring():
    """Each tool's description is the wrapped tool function's docstring."""
    from edgar_mcp import tools

    tool = await server.mcp.get_tool("resolve_company")
    assert tool.description == tools.resolve_company.__doc__


@respx.mock
async def test_resolve_company_through_mcp(shared_client):
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    respx.get(submissions_url("0000320193")).mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_JSON)
    )

    result = await server.mcp.call_tool("resolve_company", {"query": "AAPL"})

    data = result.structured_content
    assert data["cik"] == "0000320193"
    assert data["name"] == "Apple Inc."
    assert data["source_url"] == submissions_url("0000320193")


@respx.mock
async def test_list_filings_through_mcp(shared_client):
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    respx.get(submissions_url("0000320193")).mock(
        return_value=httpx.Response(200, json=SUBMISSIONS_JSON)
    )

    result = await server.mcp.call_tool(
        "list_filings", {"cik_or_ticker": "AAPL", "form_type": "10-K"}
    )

    data = result.structured_content
    assert data["returned_filings"] == 1
    assert data["filings"][0]["form"] == "10-K"


@respx.mock
async def test_get_financial_concept_through_mcp(shared_client):
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    respx.get(company_concept_url("0000320193", "NetIncomeLoss")).mock(
        return_value=httpx.Response(200, json=CONCEPT_JSON)
    )

    result = await server.mcp.call_tool(
        "get_financial_concept", {"cik_or_ticker": "320193", "concept": "NetIncomeLoss"}
    )

    data = result.structured_content
    assert data["concept"] == "NetIncomeLoss"
    assert data["observations"][0]["value"] == 96995000000


@respx.mock
async def test_list_concepts_through_mcp(shared_client):
    respx.get(company_tickers_url()).mock(return_value=httpx.Response(200, json=TICKERS_JSON))
    respx.get(company_facts_url("0000320193")).mock(
        return_value=httpx.Response(200, json=FACTS_JSON)
    )

    result = await server.mcp.call_tool(
        "list_concepts", {"cik_or_ticker": "AAPL", "search": "income"}
    )

    data = result.structured_content
    assert data["total_concepts"] == 1
    assert data["concepts"][0]["concept"] == "NetIncomeLoss"
    assert data["concepts"][0]["observation_count"] == 1
    assert data["source_url"] == company_facts_url("0000320193")


async def test_invalid_input_becomes_mcp_tool_error(shared_client):
    """A tool-layer InvalidInputError surfaces as a clean MCP ToolError."""
    with pytest.raises(MCPToolError) as excinfo:
        await server.mcp.call_tool(
            "get_financial_concept", {"cik_or_ticker": "AAPL", "concept": "Not Valid!"}
        )
    assert "PascalCase" in str(excinfo.value)


async def test_missing_user_agent_becomes_mcp_tool_error(monkeypatch):
    """With no shared client and no EDGAR_USER_AGENT, calls fail as MCP errors."""
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.delenv("EDGAR_USER_AGENT", raising=False)

    with pytest.raises(MCPToolError):
        await server.mcp.call_tool("resolve_company", {"query": "AAPL"})


def test_get_client_is_shared_singleton(monkeypatch):
    """_get_client builds once and returns the same instance thereafter."""
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setenv("EDGAR_USER_AGENT", UA)

    first = server._get_client()
    second = server._get_client()
    assert first is second


def test_get_client_missing_ua_raises(monkeypatch):
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.delenv("EDGAR_USER_AGENT", raising=False)

    with pytest.raises(MissingUserAgentError):
        server._get_client()
