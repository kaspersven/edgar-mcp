# EDGAR MCP Server

Read-only MCP server exposing SEC EDGAR filings and XBRL financials to AI agents. stdio transport.

## Out of scope (do not build here)
No backtesting, analysis, market data, portfolio logic, or LLM calls. Data access only. Do not add features beyond the four tools below.

## Stack
Python 3.12 · fastmcp · httpx · pydantic · pytest · ruff · uv.
Layers: `client.py` (HTTP: rate limit, cache, User-Agent) -> `tools.py` (typed tools, validation, caps) -> `server.py` (registers tools, stdio entrypoint).

## EDGAR API rules (non-negotiable)
- Public domain, no API key.
- Every request sends a descriptive `User-Agent` from env var `EDGAR_USER_AGENT` (e.g. "EDGAR-MCP contact@example.com"). Missing UA = blocked by SEC.
- Respect 10 req/s: client-side rate limit + exponential backoff on 429/403.
- Cache ticker map, submissions, facts.
- Endpoints (verify against current SEC docs):
  - Ticker->CIK: `https://www.sec.gov/files/company_tickers.json`
  - Submissions: `https://data.sec.gov/submissions/CIK{cik10}.json`
  - Concept: `https://data.sec.gov/api/xbrl/companyconcept/CIK{cik10}/us-gaap/{concept}.json`
  - Facts: `https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json`
  - `{cik10}` = CIK zero-padded to 10 digits.

## Tools (keep to these four)
1. `resolve_company(query)` -> CIK, name, SIC, exchanges, fiscal year end.
2. `list_filings(cik_or_ticker, form_type=None, limit=10)` -> filings: type, date, accession, URL.
3. `get_financial_concept(cik_or_ticker, concept, ...)` -> one XBRL concept time series.
4. `get_company_facts(cik_or_ticker, concepts=None)` -> bundled key financials.

Each tool: full type hints; docstring stating what it does and when to use it (the model reads this to choose tools); validate inputs (ticker format, CIK padding, allowed form types); cap result sizes (never return full filing bodies); include the SEC source URL in every response; pydantic models for returns.

## Data handling
Clean structurally (parse, normalize and expose units, ISO dates, dedup) and attach provenance to every value (tag, filing date, accession, form, source URL). Do not normalize opinionatedly: if multiple tags/values fit, surface them with filing dates rather than silently picking one. No point-in-time selection or restatement handling here.

## Conventions & workflow
- Full type hints; pydantic returns; `ruff` clean before every commit.
- Tests per tool: mock all EDGAR HTTP (no live network in tests); assert parsing, validation, rate-limit/cache.
- One task per session; `/clear` between tasks; restate the plan before coding; test-first on parsing/validation; end each task with ruff clean + tests green + one descriptive commit.

## Done when
Runs over stdio, registers in Claude Desktop, all four tools work live with rate limiting and caching, tests pass, README has setup command + architecture diagram.
