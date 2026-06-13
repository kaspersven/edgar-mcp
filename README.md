# EDGAR MCP

Read-only [MCP](https://modelcontextprotocol.io) server exposing **SEC EDGAR**
filings and XBRL financials to AI agents over stdio. Data access only — no
analysis, market data, or LLM calls.

## Tools

| Tool | Purpose |
| --- | --- |
| `resolve_company(query)` | Resolve a ticker or name to CIK, name, SIC, exchanges, fiscal year end. |
| `list_filings(cik_or_ticker, form_type=None, limit=10)` | List filings: type, date, accession, URL. |
| `get_financial_concept(cik_or_ticker, concept, ...)` | One XBRL concept as a time series. |
| `get_company_facts(cik_or_ticker, concepts=None)` | Bundled key financials. |
| `list_concepts(cik_or_ticker, taxonomy=None, search=None, ...)` | Discover which XBRL concepts a company reports (names, labels, units, counts). |

Every response includes the SEC source URL, and every value carries provenance
(tag, filing date, accession, form).

## Setup

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync
```

SEC requires a descriptive `User-Agent` on every request. Set it via env var
(missing UA = blocked by SEC):

```bash
export EDGAR_USER_AGENT="Your Name your-email@example.com"
```

Run the server over stdio:

```bash
uv run edgar-mcp
```

### Claude Desktop

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "edgar": {
      "command": "uv",
      "args": ["--directory", "/path/to/edgar-mcp", "run", "edgar-mcp"],
      "env": { "EDGAR_USER_AGENT": "Your Name your-email@example.com" }
    }
  }
}
```

#### Windows + WSL

If the project lives in WSL but Claude Desktop runs on Windows, launch through
`wsl.exe` and set the User-Agent with `env` rather than a login shell:

```json
{
  "mcpServers": {
    "edgar": {
      "command": "wsl.exe",
      "args": [
        "--cd", "/home/you/edgar-mcp",
        "--", "env", "EDGAR_USER_AGENT=Your Name your-email@example.com",
        "/home/you/.local/bin/uv", "run", "edgar-mcp"
      ]
    }
  }
}
```

Do **not** wrap the command in `bash -lic`: a login/interactive shell prints the
distro's MOTD banner to stdout, and since MCP speaks JSON-RPC over stdout those
banner lines surface as "not valid JSON" and the server fails to register. Use
the absolute path to `uv` so no PATH resolution is needed.

## Architecture

Three layers, each depending only on the one below it:

```
┌─────────────────────────────────────────────────────────┐
│  server.py    registers tools, stdio MCP entrypoint      │
├─────────────────────────────────────────────────────────┤
│  tools.py     typed tools, input validation, result      │
│               caps, pydantic returns, provenance         │
├─────────────────────────────────────────────────────────┤
│  client.py    HTTP: User-Agent, 10 req/s rate limit,     │
│               backoff on 429/403, response cache         │
├─────────────────────────────────────────────────────────┤
│  models.py    pydantic return models (shared)            │
└─────────────────────────────────────────────────────────┘
                          │
                          ▼
                  SEC EDGAR public API
        www.sec.gov · data.sec.gov  (no API key)
```

## Development

```bash
uv run ruff check .
uv run pytest
```

All EDGAR HTTP is mocked in tests — no live network.
