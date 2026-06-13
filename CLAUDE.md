# EDGAR MCP Server

Read-only MCP server exposing SEC EDGAR filings and XBRL financials to AI agents. stdio transport.

## Out of scope (do not build here)
No backtesting, analysis, market data, portfolio logic, or LLM calls. Data access only. Do not add features beyond the five tools below.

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

## Tools (keep to these five)
1. `resolve_company(query)` -> CIK, name, SIC, exchanges, fiscal year end.
2. `list_filings(cik_or_ticker, form_type=None, limit=10)` -> filings: type, date, accession, URL.
3. `get_financial_concept(cik_or_ticker, concept, ...)` -> one XBRL concept time series.
4. `get_company_facts(cik_or_ticker, concepts=None)` -> bundled key financials.
5. `list_concepts(cik_or_ticker, taxonomy=None, search=None, limit=...)` -> discovery: the XBRL concepts a company has reported (taxonomy, tag, label, units, observation count), filterable by taxonomy and case-insensitive substring search, most-reported-first. Names only, no values — pair with get_financial_concept/get_company_facts to fetch series.

Each tool: full type hints; docstring stating what it does and when to use it (the model reads this to choose tools); validate inputs (ticker format, CIK padding, allowed form types); cap result sizes (never return full filing bodies); include the SEC source URL in every response; pydantic models for returns.

## Data handling
Clean structurally (parse, normalize and expose units, ISO dates, dedup) and attach provenance to every value (tag, filing date, accession, form, source URL). Do not normalize opinionatedly: if multiple tags/values fit, surface them with filing dates rather than silently picking one. No point-in-time selection or restatement handling here.

## Conventions & workflow
- Full type hints; pydantic returns; `ruff` clean before every commit.
- Tests per tool: mock all EDGAR HTTP (no live network in tests); assert parsing, validation, rate-limit/cache.
- One task per session; `/clear` between tasks; restate the plan before coding; test-first on parsing/validation; end each task with ruff clean + tests green + one descriptive commit.

## Done when
Runs over stdio, registers in Claude Desktop, all five tools work live with rate limiting and caching, tests pass, README has setup command + architecture diagram.
