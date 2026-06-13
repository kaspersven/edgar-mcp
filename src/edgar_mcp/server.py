"""MCP server entrypoint.

Registers the five EDGAR tools and runs over stdio transport.

A single process-wide :class:`EdgarClient` (built from the ``EDGAR_USER_AGENT``
env var) backs every tool, so the ``client`` argument the tool functions take is
hidden from the MCP surface. The client is built lazily on first use: a missing
User-Agent therefore surfaces as a clean per-tool error rather than crashing the
server before it can even list its tools. Tool-layer errors (``ToolError`` and
its subclasses) and client errors (``EdgarError``, including
``MissingUserAgentError`` and HTTP failures) are translated into FastMCP
``ToolError``s with a readable message.
"""

from __future__ import annotations

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError as MCPToolError

from . import tools
from .client import DEFAULT_TAXONOMY, EdgarClient, EdgarError
from .models import Company, CompanyFacts, ConceptList, FilingList, FinancialConcept
from .tools import (
    DEFAULT_CONCEPT_LIMIT,
    DEFAULT_CONCEPTS_LIMIT,
    DEFAULT_FACTS_PER_CONCEPT,
    DEFAULT_FILINGS_LIMIT,
    ToolError,
)

mcp: FastMCP = FastMCP(
    "edgar-mcp",
    instructions=(
        "Read-only access to SEC EDGAR. Resolve a company to its CIK with "
        "resolve_company, list its filings with list_filings, and read its XBRL "
        "financials with get_financial_concept (one line item) or "
        "get_company_facts (a key-financials bundle). To discover which concepts "
        "a company actually reports before fetching values, use list_concepts. "
        "Every result includes the SEC source URL it was built from."
    ),
)

_client: EdgarClient | None = None


def _get_client() -> EdgarClient:
    """Return the process-wide EdgarClient, building it on first use.

    Construction reads ``EDGAR_USER_AGENT`` and raises ``MissingUserAgentError``
    when it is unset; building lazily lets that surface as a clean tool error on
    invocation instead of crashing the server at startup.
    """
    global _client
    if _client is None:
        _client = EdgarClient()
    return _client


# Tool wrappers ----------------------------------------------------------------
#
# Each wrapper hides the shared `client` argument and translates tool/client
# errors into FastMCP ToolErrors. Descriptions are taken from the wrapped tool
# functions so the model reads the same docstring used everywhere else, with no
# drift.


@mcp.tool(description=tools.resolve_company.__doc__)
async def resolve_company(query: str) -> Company:
    try:
        return await tools.resolve_company(_get_client(), query)
    except (ToolError, EdgarError) as exc:
        raise MCPToolError(str(exc)) from exc


@mcp.tool(description=tools.list_filings.__doc__)
async def list_filings(
    cik_or_ticker: str,
    form_type: str | None = None,
    limit: int = DEFAULT_FILINGS_LIMIT,
) -> FilingList:
    try:
        return await tools.list_filings(_get_client(), cik_or_ticker, form_type, limit)
    except (ToolError, EdgarError) as exc:
        raise MCPToolError(str(exc)) from exc


@mcp.tool(description=tools.get_financial_concept.__doc__)
async def get_financial_concept(
    cik_or_ticker: str,
    concept: str,
    taxonomy: str = DEFAULT_TAXONOMY,
    unit: str | None = None,
    limit: int = DEFAULT_CONCEPT_LIMIT,
) -> FinancialConcept:
    try:
        return await tools.get_financial_concept(
            _get_client(),
            cik_or_ticker,
            concept,
            taxonomy=taxonomy,
            unit=unit,
            limit=limit,
        )
    except (ToolError, EdgarError) as exc:
        raise MCPToolError(str(exc)) from exc


@mcp.tool(description=tools.get_company_facts.__doc__)
async def get_company_facts(
    cik_or_ticker: str,
    concepts: list[str] | None = None,
    per_concept_limit: int = DEFAULT_FACTS_PER_CONCEPT,
) -> CompanyFacts:
    try:
        return await tools.get_company_facts(
            _get_client(),
            cik_or_ticker,
            concepts,
            per_concept_limit=per_concept_limit,
        )
    except (ToolError, EdgarError) as exc:
        raise MCPToolError(str(exc)) from exc


@mcp.tool(description=tools.list_concepts.__doc__)
async def list_concepts(
    cik_or_ticker: str,
    taxonomy: str | None = None,
    search: str | None = None,
    limit: int = DEFAULT_CONCEPTS_LIMIT,
) -> ConceptList:
    try:
        return await tools.list_concepts(
            _get_client(),
            cik_or_ticker,
            taxonomy,
            search,
            limit=limit,
        )
    except (ToolError, EdgarError) as exc:
        raise MCPToolError(str(exc)) from exc


def main() -> None:
    """Run the EDGAR MCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
