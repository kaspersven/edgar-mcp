"""Typed EDGAR tools: validation, result caps, provenance.

The five tools (resolve_company, list_filings, get_financial_concept,
get_company_facts, list_concepts) live here. Each validates inputs, caps result
sizes, returns pydantic models, and includes the SEC source URL.

This module also owns ``resolve_cik``, the shared ticker/CIK -> padded-CIK
resolver that every company-scoped tool depends on.
"""

from __future__ import annotations

import re

from pydantic import ValidationError

from .client import (
    DEFAULT_TAXONOMY,
    EdgarClient,
    EdgarHTTPError,
    company_concept_url,
    company_facts_url,
    filing_document_url,
    filing_index_url,
    pad_cik,
    submissions_url,
)
from .models import (
    Company,
    CompanyFacts,
    ConceptFacts,
    ConceptList,
    ConceptObservation,
    ConceptSummary,
    Filing,
    FilingList,
    FinancialConcept,
)

# --- Limits --------------------------------------------------------------------

DEFAULT_CONCEPT_LIMIT = 40
MAX_CONCEPT_LIMIT = 500

DEFAULT_FACTS_PER_CONCEPT = 8
MAX_FACTS_PER_CONCEPT = 200
MAX_FACTS_CONCEPTS = 50

DEFAULT_FILINGS_LIMIT = 10
MAX_FILINGS_LIMIT = 100

DEFAULT_CONCEPTS_LIMIT = 100
MAX_CONCEPTS_LIMIT = 1000

# Bounds the optional substring search so a pathological value can't be passed
# straight through into the response echo.
MAX_SEARCH_LEN = 100

# Default bundle of widely-reported key financials, used when no concepts are
# named. Revenue is surfaced under both the legacy and ASC-606 tags rather than
# picking one; absent tags simply appear in missing_concepts.
DEFAULT_KEY_CONCEPTS = (
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "CostOfRevenue",
    "GrossProfit",
    "OperatingIncomeLoss",
    "NetIncomeLoss",
    "EarningsPerShareBasic",
    "EarningsPerShareDiluted",
    "Assets",
    "Liabilities",
    "StockholdersEquity",
    "CashAndCashEquivalentsAtCarryingValue",
    "NetCashProvidedByUsedInOperatingActivities",
)

# --- Input patterns ------------------------------------------------------------

# A CIK: 1-10 digits, optionally prefixed with a case-insensitive "CIK".
_CIK_RE = re.compile(r"^(?:CIK)?(\d{1,10})$", re.IGNORECASE)
# A ticker: starts with a letter, then letters/digits/dot/hyphen (e.g. BRK-B, BF.B).
_TICKER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9.\-]{0,9}$")
# An XBRL concept tag: PascalCase-ish, alphanumeric only (e.g. NetIncomeLoss).
_CONCEPT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
# An XBRL taxonomy namespace: lowercase letters/digits/hyphen (e.g. us-gaap, ifrs-full).
_TAXONOMY_RE = re.compile(r"^[a-z][a-z0-9-]*$")
# A filing form type: alphanumerics plus space/hyphen/slash (e.g. 10-K, S-1/A, DEF 14A).
_FORM_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 /\-]{0,19}$")


# --- Errors --------------------------------------------------------------------


class ToolError(Exception):
    """Base class for tool-layer errors surfaced to callers."""


class InvalidInputError(ToolError):
    """An argument failed validation before any request was made."""


class CompanyNotFoundError(ToolError):
    """No company matched the given ticker."""


class ConceptNotFoundError(ToolError):
    """The company never reported the requested XBRL concept."""


# --- Resolution ----------------------------------------------------------------


def _lookup_ticker(data: object, ticker: str) -> int | None:
    """Find a CIK for ``ticker`` in SEC's company_tickers map (case-insensitive)."""
    if not isinstance(data, dict):
        return None
    for row in data.values():
        if isinstance(row, dict) and str(row.get("ticker", "")).upper() == ticker:
            try:
                return int(row["cik_str"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


async def resolve_cik(client: EdgarClient, cik_or_ticker: str) -> str:
    """Resolve a ticker or CIK to a zero-padded 10-digit CIK.

    Numeric input (optionally "CIK"-prefixed) is treated as a CIK and padded
    without a network call. Otherwise the value is validated as a ticker and
    looked up in SEC's company_tickers map (case-insensitive).

    Raises:
        InvalidInputError: the value is neither a valid CIK nor a valid ticker.
        CompanyNotFoundError: a valid ticker that matches no company.
    """
    raw = cik_or_ticker.strip()
    if not raw:
        raise InvalidInputError("cik_or_ticker must not be empty.")

    cik_match = _CIK_RE.match(raw)
    if cik_match:
        return pad_cik(cik_match.group(1))

    if not _TICKER_RE.match(raw):
        raise InvalidInputError(
            f"{cik_or_ticker!r} is neither a valid CIK (digits) nor a valid ticker."
        )

    ticker = raw.upper()
    data = await client.fetch_company_tickers()
    cik = _lookup_ticker(data, ticker)
    if cik is None:
        raise CompanyNotFoundError(f"No company found for ticker {ticker!r}.")
    return pad_cik(cik)


# --- resolve_company -----------------------------------------------------------

# A fiscal-year-end as SEC reports it: exactly four digits, MMDD.
_FYE_RE = re.compile(r"^(\d{2})(\d{2})$")


def _clean_str(value: object) -> str | None:
    """Return a stripped non-empty string, or None for anything else/blank."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _clean_str_list(value: object) -> list[str]:
    """Normalize a JSON array into a list of stripped, non-empty strings."""
    if not isinstance(value, list):
        return []
    cleaned: list[str] = []
    for item in value:
        text = _clean_str(item)
        if text is not None:
            cleaned.append(text)
    return cleaned


def _normalize_fiscal_year_end(value: object) -> tuple[str | None, str | None]:
    """Split a fiscal-year-end into its raw MMDD form and a 'MM-DD' normalization.

    SEC reports fiscal year end as a four-digit MMDD string (e.g. '0928'). The
    raw value is preserved as reported; the normalized form is only produced
    when it parses as a real calendar month/day, otherwise it is None.
    """
    raw = _clean_str(value)
    if raw is None:
        return None, None
    match = _FYE_RE.match(raw)
    if not match:
        return raw, None
    month, day = int(match.group(1)), int(match.group(2))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return raw, None
    return raw, f"{month:02d}-{day:02d}"


async def resolve_company(client: EdgarClient, query: str) -> Company:
    """Resolve a company to its identity and classification from SEC submissions.

    Use this to look up who a company is — its CIK, legal name, SIC industry
    code, the exchanges and tickers it trades under, and its fiscal year end —
    starting from either a ticker or a CIK. This is usually the first call when
    you have a name or symbol and need the CIK that the other tools require.

    Args:
        query: A ticker ("AAPL", "BRK-B") or a CIK ("320193" or "0000320193").
            Tickers are resolved via SEC's company_tickers map.

    Returns:
        A Company with the zero-padded CIK, name, SIC code and description,
        tickers, exchanges, and fiscal year end (both the raw MMDD string and a
        normalized 'MM-DD' form), plus the SEC submissions source URL. Fields
        absent from the submissions payload are returned as None or empty lists
        rather than guessed.

    Raises:
        InvalidInputError: the query is neither a valid CIK nor a valid ticker.
        CompanyNotFoundError: a valid ticker that matches no company.
    """
    cik = await resolve_cik(client, query)
    source_url = submissions_url(cik)

    data = await client.fetch_submissions(cik)
    payload = data if isinstance(data, dict) else {}

    fiscal_year_end, fiscal_year_end_month_day = _normalize_fiscal_year_end(
        payload.get("fiscalYearEnd")
    )

    return Company(
        cik=cik,
        name=_clean_str(payload.get("name")),
        sic=_clean_str(payload.get("sic")),
        sic_description=_clean_str(payload.get("sicDescription")),
        tickers=_clean_str_list(payload.get("tickers")),
        exchanges=_clean_str_list(payload.get("exchanges")),
        fiscal_year_end=fiscal_year_end,
        fiscal_year_end_month_day=fiscal_year_end_month_day,
        entity_type=_clean_str(payload.get("entityType")),
        source_url=source_url,
    )


# --- get_financial_concept -----------------------------------------------------


def _observation_identity(obs: ConceptObservation) -> tuple:
    """Full-record identity used to drop exact duplicates only.

    Two facts are duplicates only if they agree on every field, including the
    source filing. Differing values for the same period (restatements) have
    different identities and are therefore kept.
    """
    return (
        obs.unit,
        obs.start,
        obs.end,
        obs.value,
        obs.accession,
        obs.form,
        obs.filed,
        obs.fiscal_year,
        obs.fiscal_period,
        obs.frame,
    )


def _parse_observation(
    point: object, unit: str, tag: str, source_url: str
) -> ConceptObservation | None:
    """Parse one raw fact dict into a ConceptObservation, or None if malformed."""
    if not isinstance(point, dict):
        return None
    try:
        return ConceptObservation(
            value=point.get("val"),
            unit=unit,
            start=point.get("start"),
            end=point.get("end"),
            fiscal_year=point.get("fy"),
            fiscal_period=point.get("fp"),
            frame=point.get("frame"),
            tag=tag,
            accession=point.get("accn"),
            form=point.get("form", ""),
            filed=point.get("filed"),
            source_url=source_url,
        )
    except ValidationError:
        return None


def _collect_observations(
    units_map: dict, *, source_url: str, tag: str, unit_filter: str | None
) -> tuple[list[ConceptObservation], int]:
    """Parse, dedup, and sort all observations in a concept's units map.

    Drops only exact duplicates (every field equal, including provenance) so
    restated values for the same period survive. Sorts most-recent-first by
    period end, breaking ties on filing date. Returns the observations and their
    distinct count (before any result-size cap).
    """
    observations: list[ConceptObservation] = []
    seen: set[tuple] = set()
    for unit_name, points in units_map.items():
        if unit_filter is not None and unit_name != unit_filter:
            continue
        if not isinstance(points, list):
            continue
        for point in points:
            obs = _parse_observation(point, unit_name, tag, source_url)
            if obs is None:
                continue
            identity = _observation_identity(obs)
            if identity in seen:
                continue
            seen.add(identity)
            observations.append(obs)

    observations.sort(key=lambda o: (o.end, o.filed), reverse=True)
    return observations, len(observations)


async def get_financial_concept(
    client: EdgarClient,
    cik_or_ticker: str,
    concept: str,
    *,
    taxonomy: str = DEFAULT_TAXONOMY,
    unit: str | None = None,
    limit: int = DEFAULT_CONCEPT_LIMIT,
) -> FinancialConcept:
    """Fetch one XBRL financial concept's reported time series for a company.

    Use this when you need the history of a single line item — for example
    Revenues, NetIncomeLoss, Assets, or EarningsPerShareDiluted — as reported
    across a company's filings, with each value's provenance. For a bundle of
    several key financials at once, use get_company_facts instead.

    Args:
        cik_or_ticker: A ticker ("AAPL", "BRK-B") or a CIK ("320193" or
            "0000320193"). Tickers are resolved via SEC's company_tickers map.
        concept: The XBRL tag in PascalCase, e.g. "Revenues", "NetIncomeLoss".
        taxonomy: XBRL taxonomy namespace; defaults to "us-gaap". Other values
            include "dei", "ifrs-full", and "srt".
        unit: Optional unit filter, e.g. "USD", "USD/shares", "shares". When
            omitted, observations for every reported unit are returned.
        limit: Maximum observations to return, most-recent-first. Defaults to
            40; values above the hard cap of 500 are clamped.

    Returns:
        A FinancialConcept with the concept metadata, the units present, and a
        deduplicated, most-recent-first list of observations. Each observation
        carries its value, unit, period, and provenance (tag, accession, form,
        filed date, SEC source URL). Restated values for the same period are
        surfaced together with their filing dates rather than collapsed.
        total_observations reports the distinct count after dedup, which may
        exceed the number returned once the limit applies.

    Raises:
        InvalidInputError: the concept, taxonomy, unit, or limit is invalid.
        CompanyNotFoundError: the ticker matches no company.
        ConceptNotFoundError: the company never reported the concept.
    """
    concept = concept.strip()
    if not _CONCEPT_RE.match(concept):
        raise InvalidInputError(
            f"concept {concept!r} must be an XBRL tag in PascalCase (letters and digits only)."
        )

    taxonomy_norm = taxonomy.strip().lower()
    if not _TAXONOMY_RE.match(taxonomy_norm):
        raise InvalidInputError(
            f"taxonomy {taxonomy!r} must be a namespace like 'us-gaap' or 'ifrs-full'."
        )

    if limit < 1:
        raise InvalidInputError("limit must be >= 1.")
    capped = min(limit, MAX_CONCEPT_LIMIT)

    cik = await resolve_cik(client, cik_or_ticker)
    source_url = company_concept_url(cik, concept, taxonomy_norm)

    try:
        data = await client.fetch_company_concept(cik, concept, taxonomy_norm)
    except EdgarHTTPError as exc:
        if exc.status_code == 404:
            raise ConceptNotFoundError(
                f"No {taxonomy_norm} concept {concept!r} reported for CIK {cik}."
            ) from exc
        raise

    payload = data if isinstance(data, dict) else {}
    units_map = payload.get("units")
    if not isinstance(units_map, dict):
        units_map = {}
    available_units = sorted(units_map)

    if unit is not None and unit not in units_map:
        raise InvalidInputError(
            f"unit {unit!r} is not reported for {concept!r}; available units: {available_units}."
        )

    tag = str(payload.get("tag", concept))

    observations, total = _collect_observations(
        units_map, source_url=source_url, tag=tag, unit_filter=unit
    )
    observations = observations[:capped]

    return FinancialConcept(
        cik=cik,
        entity_name=payload.get("entityName"),
        taxonomy=str(payload.get("taxonomy", taxonomy_norm)),
        concept=tag,
        label=payload.get("label"),
        description=payload.get("description"),
        units=available_units,
        observations=observations,
        total_observations=total,
        returned_observations=len(observations),
        source_url=source_url,
    )


# --- get_company_facts ----------------------------------------------------------


def _validate_concepts(concepts: list[str] | None) -> list[str]:
    """Normalize and validate the requested concept list.

    Returns the default key set when ``concepts`` is None. Strips blanks,
    de-duplicates while preserving order, and validates each name as an XBRL
    tag. Raises InvalidInputError on a bad name, an empty explicit list, or
    more than MAX_FACTS_CONCEPTS names.
    """
    if concepts is None:
        return list(DEFAULT_KEY_CONCEPTS)

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in concepts:
        name = raw.strip()
        if not name:
            continue
        if not _CONCEPT_RE.match(name):
            raise InvalidInputError(
                f"concept {raw!r} must be an XBRL tag in PascalCase (letters and digits only)."
            )
        if name not in seen:
            seen.add(name)
            cleaned.append(name)

    if not cleaned:
        raise InvalidInputError("concepts must contain at least one valid XBRL tag.")
    if len(cleaned) > MAX_FACTS_CONCEPTS:
        raise InvalidInputError(
            f"too many concepts requested ({len(cleaned)}); the cap is {MAX_FACTS_CONCEPTS}."
        )
    return cleaned


async def get_company_facts(
    client: EdgarClient,
    cik_or_ticker: str,
    concepts: list[str] | None = None,
    *,
    per_concept_limit: int = DEFAULT_FACTS_PER_CONCEPT,
) -> CompanyFacts:
    """Fetch a bundle of key financial concepts for a company in one call.

    Use this for a quick financial snapshot — several headline line items
    (revenue, net income, assets, equity, cash flow, …) returned together,
    most-recent-first, with provenance on every value. For the full history of a
    single line item, use get_financial_concept instead.

    Args:
        cik_or_ticker: A ticker ("AAPL", "BRK-B") or a CIK ("320193" or
            "0000320193"). Tickers are resolved via SEC's company_tickers map.
        concepts: XBRL tags in PascalCase to fetch, e.g. ["Revenues", "Assets"].
            When omitted, a default set of widely-reported key financials is
            used. Each name is searched across every taxonomy present, so the
            same name may yield multiple entries (e.g. us-gaap and dei).
        per_concept_limit: Maximum observations returned per concept,
            most-recent-first. Defaults to 8; values above the hard cap of 200
            are clamped.

    Returns:
        A CompanyFacts bundle with one ConceptFacts entry per (taxonomy,
        concept) match, the requested concept names, and the names reported
        under no taxonomy (missing_concepts). Every observation carries its
        value, unit, period, and provenance, sharing the single companyfacts
        source URL. Restated values for a period are surfaced together rather
        than collapsed.

    Raises:
        InvalidInputError: a concept name, the concept list, or the limit is invalid.
        CompanyNotFoundError: the ticker matches no company.
    """
    requested = _validate_concepts(concepts)

    if per_concept_limit < 1:
        raise InvalidInputError("per_concept_limit must be >= 1.")
    capped = min(per_concept_limit, MAX_FACTS_PER_CONCEPT)

    cik = await resolve_cik(client, cik_or_ticker)
    source_url = company_facts_url(cik)

    data = await client.fetch_company_facts(cik)
    payload = data if isinstance(data, dict) else {}
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        facts = {}

    found: list[ConceptFacts] = []
    matched: set[str] = set()
    # Iterate taxonomies in a stable order so output is deterministic, and
    # within each, the requested concepts in their requested order.
    for taxonomy in sorted(facts):
        taxonomy_concepts = facts[taxonomy]
        if not isinstance(taxonomy_concepts, dict):
            continue
        for name in requested:
            entry = taxonomy_concepts.get(name)
            if not isinstance(entry, dict):
                continue
            units_map = entry.get("units")
            if not isinstance(units_map, dict):
                units_map = {}
            observations, total = _collect_observations(
                units_map, source_url=source_url, tag=name, unit_filter=None
            )
            limited = observations[:capped]
            matched.add(name)
            found.append(
                ConceptFacts(
                    taxonomy=taxonomy,
                    concept=name,
                    label=entry.get("label"),
                    description=entry.get("description"),
                    units=sorted(units_map),
                    observations=limited,
                    total_observations=total,
                    returned_observations=len(limited),
                )
            )

    missing = [name for name in requested if name not in matched]

    return CompanyFacts(
        cik=cik,
        entity_name=payload.get("entityName"),
        requested_concepts=requested,
        concepts=found,
        missing_concepts=missing,
        source_url=source_url,
    )


# --- list_concepts ---------------------------------------------------------------


def _concept_matches_search(concept: str, label: object, needle: str) -> bool:
    """Case-insensitive substring match against the tag name and label."""
    if needle in concept.lower():
        return True
    return isinstance(label, str) and needle in label.lower()


async def list_concepts(
    client: EdgarClient,
    cik_or_ticker: str,
    taxonomy: str | None = None,
    search: str | None = None,
    *,
    limit: int = DEFAULT_CONCEPTS_LIMIT,
) -> ConceptList:
    """List the XBRL concepts a company has actually reported, for discovery.

    Use this when you do not yet know which concept tag to ask for: it returns
    the line items a company has tagged in its filings — each with its taxonomy,
    tag name, human label, units, and how many observations exist — so you can
    then fetch a series with get_financial_concept or get_company_facts. It does
    NOT return any values; it is a menu of what is available, most-reported-first.

    Args:
        cik_or_ticker: A ticker ("AAPL", "BRK-B") or a CIK ("320193" or
            "0000320193"). Tickers are resolved via SEC's company_tickers map.
        taxonomy: Optional taxonomy filter, e.g. "us-gaap", "dei", "ifrs-full".
            When omitted, concepts from every taxonomy present are listed.
        search: Optional case-insensitive substring matched against each tag name
            and label, e.g. "revenue" or "cash". When omitted, no text filter is
            applied.
        limit: Maximum concepts to return, most-reported-first. Defaults to 100;
            values above the hard cap of 1000 are clamped.

    Returns:
        A ConceptList with one ConceptSummary per matched (taxonomy, concept),
        ordered by observation count (descending), then taxonomy and tag. It
        reports the filters applied, total_concepts matching before the limit,
        returned_concepts, a truncated flag, and the companyfacts source URL.

    Raises:
        InvalidInputError: the taxonomy, search, or limit is invalid.
        CompanyNotFoundError: the ticker matches no company.
    """
    taxonomy_filter: str | None = None
    if taxonomy is not None:
        taxonomy_norm = taxonomy.strip().lower()
        if not _TAXONOMY_RE.match(taxonomy_norm):
            raise InvalidInputError(
                f"taxonomy {taxonomy!r} must be a namespace like 'us-gaap' or 'ifrs-full'."
            )
        taxonomy_filter = taxonomy_norm

    needle: str | None = None
    if search is not None:
        stripped = search.strip()
        if stripped:
            if len(stripped) > MAX_SEARCH_LEN:
                raise InvalidInputError(
                    f"search must be at most {MAX_SEARCH_LEN} characters."
                )
            needle = stripped.lower()

    if limit < 1:
        raise InvalidInputError("limit must be >= 1.")
    capped = min(limit, MAX_CONCEPTS_LIMIT)

    cik = await resolve_cik(client, cik_or_ticker)
    source_url = company_facts_url(cik)

    data = await client.fetch_company_facts(cik)
    payload = data if isinstance(data, dict) else {}
    facts = payload.get("facts")
    if not isinstance(facts, dict):
        facts = {}

    summaries: list[ConceptSummary] = []
    for tax_name in facts:
        if taxonomy_filter is not None and tax_name != taxonomy_filter:
            continue
        tax_concepts = facts[tax_name]
        if not isinstance(tax_concepts, dict):
            continue
        for concept_name, entry in tax_concepts.items():
            if not isinstance(entry, dict):
                continue
            label = entry.get("label")
            if needle is not None and not _concept_matches_search(concept_name, label, needle):
                continue
            units_map = entry.get("units")
            if not isinstance(units_map, dict):
                units_map = {}
            # Reuse the shared parser/dedup so the count matches what fetching the
            # concept would actually yield, rather than a raw point tally.
            _, total = _collect_observations(
                units_map, source_url=source_url, tag=concept_name, unit_filter=None
            )
            summaries.append(
                ConceptSummary(
                    taxonomy=tax_name,
                    concept=concept_name,
                    label=label if isinstance(label, str) else None,
                    units=sorted(units_map),
                    observation_count=total,
                )
            )

    # Most-reported-first surfaces the meatiest concepts; ties broken stably by
    # taxonomy then tag so output is deterministic.
    summaries.sort(key=lambda s: (-s.observation_count, s.taxonomy, s.concept))
    total_concepts = len(summaries)
    returned = summaries[:capped]

    return ConceptList(
        cik=cik,
        entity_name=payload.get("entityName"),
        taxonomy=taxonomy_filter,
        search=needle,
        concepts=returned,
        total_concepts=total_concepts,
        returned_concepts=len(returned),
        truncated=total_concepts > len(returned),
        source_url=source_url,
    )


# --- list_filings ---------------------------------------------------------------


def _optional_date(value: object) -> str | None:
    """Return a non-empty date string, or None for missing/blank values.

    SEC leaves reportDate blank for some forms; an empty string would fail date
    validation, so it is treated as absent.
    """
    if isinstance(value, str) and value.strip():
        return value
    return None


def _parse_filing(
    cik: int, *, accession: object, form: object, filed: object, report: object, document: object,
    doc_description: object,
) -> Filing | None:
    """Build one Filing from the aligned columns of a recent-filings row.

    Returns None when the row lacks the accession or filing date needed to
    identify and link it.
    """
    if not isinstance(accession, str) or not accession.strip():
        return None
    filed_str = _optional_date(filed)
    if filed_str is None:
        return None

    primary_document = document if isinstance(document, str) and document.strip() else None
    document_url = (
        filing_document_url(cik, accession, primary_document) if primary_document else None
    )
    try:
        return Filing(
            form=str(form) if form is not None else "",
            filing_date=filed_str,
            report_date=_optional_date(report),
            accession=accession,
            primary_document=primary_document,
            primary_doc_description=(
                doc_description if isinstance(doc_description, str) and doc_description else None
            ),
            url=filing_index_url(cik, accession),
            document_url=document_url,
        )
    except ValidationError:
        return None


def _collect_filings(recent: object, cik: int, *, form_filter: str | None) -> list[Filing]:
    """Parse the recent-filings parallel arrays into Filings, preserving order.

    SEC stores each field (accessionNumber, form, filingDate, …) as its own
    array, aligned by index. Rows are returned most-recent-first; the optional
    form filter matches the form type case-insensitively.
    """
    if not isinstance(recent, dict):
        return []

    accessions = recent.get("accessionNumber")
    if not isinstance(accessions, list):
        return []

    def column(name: str) -> list:
        col = recent.get(name)
        return col if isinstance(col, list) else []

    forms = column("form")
    filed = column("filingDate")
    reports = column("reportDate")
    documents = column("primaryDocument")
    descriptions = column("primaryDocDescription")

    def at(col: list, i: int) -> object:
        return col[i] if i < len(col) else None

    filings: list[Filing] = []
    for i, accession in enumerate(accessions):
        form_value = at(forms, i)
        if form_filter is not None and str(form_value).upper() != form_filter:
            continue
        filing = _parse_filing(
            cik,
            accession=accession,
            form=form_value,
            filed=at(filed, i),
            report=at(reports, i),
            document=at(documents, i),
            doc_description=at(descriptions, i),
        )
        if filing is not None:
            filings.append(filing)
    return filings


async def list_filings(
    client: EdgarClient,
    cik_or_ticker: str,
    form_type: str | None = None,
    limit: int = DEFAULT_FILINGS_LIMIT,
) -> FilingList:
    """List a company's recent SEC filings, most-recent-first, with links.

    Use this to see what a company has filed — for example its latest 10-K, all
    its 8-Ks, or the most recent handful of submissions of any type — without
    fetching any filing body. Each entry carries the form type, filing date,
    accession number, and EDGAR archive URLs for the index page and primary
    document. For the financial data inside filings, use get_financial_concept
    or get_company_facts instead.

    Args:
        cik_or_ticker: A ticker ("AAPL", "BRK-B") or a CIK ("320193" or
            "0000320193"). Tickers are resolved via SEC's company_tickers map.
        form_type: Optional form-type filter, e.g. "10-K", "10-Q", "8-K". Matched
            case-insensitively against the exact form type; when omitted, all
            forms are returned.
        limit: Maximum filings to return, most-recent-first. Defaults to 10;
            values above the hard cap of 100 are clamped.

    Returns:
        A FilingList with the resolved CIK, the entity name, the form filter
        applied, and the filings. total_filings reports how many matched the
        form filter before the limit, which may exceed the number returned.

    Raises:
        InvalidInputError: the form_type or limit is invalid.
        CompanyNotFoundError: the ticker matches no company.
    """
    form_filter: str | None = None
    if form_type is not None:
        normalized = form_type.strip()
        if not _FORM_TYPE_RE.match(normalized):
            raise InvalidInputError(
                f"form_type {form_type!r} must be a form type like '10-K', '8-K', or 'DEF 14A'."
            )
        form_filter = normalized.upper()

    if limit < 1:
        raise InvalidInputError("limit must be >= 1.")
    capped = min(limit, MAX_FILINGS_LIMIT)

    cik = await resolve_cik(client, cik_or_ticker)
    source_url = submissions_url(cik)

    data = await client.fetch_submissions(cik)
    payload = data if isinstance(data, dict) else {}
    filings_section = payload.get("filings") if isinstance(payload.get("filings"), dict) else {}
    recent = filings_section.get("recent")

    # SEC splits long histories: the most recent filings live in `recent`, older
    # ones in `filings.files` pages this tool does not fetch. A non-empty `files`
    # means the list (and total_filings) cover only the recent window.
    older_pages = filings_section.get("files")
    more_available = isinstance(older_pages, list) and len(older_pages) > 0

    filings = _collect_filings(recent, int(cik), form_filter=form_filter)
    total = len(filings)
    filings = filings[:capped]

    return FilingList(
        cik=cik,
        entity_name=payload.get("name"),
        form_type=form_type,
        filings=filings,
        total_filings=total,
        returned_filings=len(filings),
        more_available=more_available,
        source_url=source_url,
    )
