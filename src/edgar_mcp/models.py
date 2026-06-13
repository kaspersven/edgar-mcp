"""Pydantic return models for the EDGAR MCP tools.

Every value carries provenance (tag, filing date, accession, form, source URL)
and every response includes the SEC source URL. Built alongside the tools.
"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field


class Company(BaseModel):
    """Identity and classification for a single company, from SEC submissions.

    The structural facts SEC reports about an entity: its CIK, name, SIC
    industry code, the exchanges and tickers it trades under, and its fiscal
    year end. Values are exposed as reported (with the raw fiscal-year-end MMDD
    string preserved alongside a normalized form) rather than opinionatedly
    reduced.
    """

    cik: str = Field(..., description="Zero-padded 10-digit CIK.")
    name: str | None = Field(None, description="Company name as reported by SEC.")
    sic: str | None = Field(
        None, description="Standard Industrial Classification code, if present."
    )
    sic_description: str | None = Field(
        None, description="Human-readable description of the SIC code, if present."
    )
    tickers: list[str] = Field(
        default_factory=list, description="Trading symbols reported for the company."
    )
    exchanges: list[str] = Field(
        default_factory=list, description="Exchanges the company's securities trade on."
    )
    fiscal_year_end: str | None = Field(
        None, description="Fiscal year end as reported, an 'MMDD' string, e.g. '0928'."
    )
    fiscal_year_end_month_day: str | None = Field(
        None, description="Fiscal year end normalized to 'MM-DD', e.g. '09-28', when parseable."
    )
    entity_type: str | None = Field(
        None, description="SEC entity type, e.g. 'operating', when present."
    )
    source_url: str = Field(..., description="SEC submissions API URL this record was built from.")


class ConceptObservation(BaseModel):
    """A single reported XBRL fact for a concept, with full provenance.

    One row of a concept's time series: the numeric value, its unit and period,
    and where it came from. Restated values for the same period appear as
    separate observations (distinguished by their filing), never merged.
    """

    value: float = Field(..., description="Reported numeric value, expressed in `unit`.")
    unit: str = Field(..., description="Unit of measure, e.g. 'USD', 'USD/shares', 'shares'.")
    start: date | None = Field(
        None, description="Period start (ISO) for duration facts; None for instant facts."
    )
    end: date = Field(..., description="Period end, or the instant date, in ISO form.")
    fiscal_year: int | None = Field(None, description="Fiscal year the fact was reported for.")
    fiscal_period: str | None = Field(None, description="Fiscal period, e.g. 'FY', 'Q1'.")
    frame: str | None = Field(None, description="SEC frame label, e.g. 'CY2009', when present.")

    # Provenance — attached to every value.
    tag: str = Field(..., description="XBRL tag this value was reported under.")
    accession: str = Field(..., description="Accession number of the source filing.")
    form: str = Field(..., description="Form type of the source filing, e.g. '10-K'.")
    filed: date = Field(..., description="Date the source filing was filed (ISO).")
    source_url: str = Field(..., description="SEC API URL this value was fetched from.")


class FinancialConcept(BaseModel):
    """One XBRL financial concept time series for a single company.

    Holds the concept's metadata, the units present in the source data, and a
    deduplicated, most-recent-first list of observations. `total_observations`
    is the distinct count after dedup and may exceed the number returned once
    the result-size cap applies.
    """

    cik: str = Field(..., description="Zero-padded 10-digit CIK.")
    entity_name: str | None = Field(None, description="Company name as reported by SEC.")
    taxonomy: str = Field(..., description="XBRL taxonomy namespace, e.g. 'us-gaap'.")
    concept: str = Field(..., description="XBRL tag / concept name.")
    label: str | None = Field(None, description="Human-readable concept label, if provided.")
    description: str | None = Field(None, description="Concept description, if provided.")
    units: list[str] = Field(
        ..., description="Units present in the source data, before any unit filter."
    )
    observations: list[ConceptObservation] = Field(
        ..., description="Deduplicated observations, most-recent-first by period end then filed."
    )
    total_observations: int = Field(
        ..., description="Distinct observations available after dedup (may exceed those returned)."
    )
    returned_observations: int = Field(
        ..., description="Number of observations actually returned after the limit cap."
    )
    source_url: str = Field(..., description="SEC companyconcept API URL for this concept.")


class ConceptFacts(BaseModel):
    """One concept's observations within a bundled company-facts response.

    Like FinancialConcept's body but without the per-concept source URL — in a
    bundle every concept shares the single companyfacts source URL held on the
    enclosing CompanyFacts. The same concept name can appear under more than one
    taxonomy; each taxonomy match is a separate ConceptFacts entry.
    """

    taxonomy: str = Field(..., description="XBRL taxonomy the concept was found under.")
    concept: str = Field(..., description="XBRL tag / concept name.")
    label: str | None = Field(None, description="Human-readable concept label, if provided.")
    description: str | None = Field(None, description="Concept description, if provided.")
    units: list[str] = Field(..., description="Units present in the source data for this concept.")
    observations: list[ConceptObservation] = Field(
        ..., description="Deduplicated observations, most-recent-first by period end then filed."
    )
    total_observations: int = Field(
        ..., description="Distinct observations available after dedup (may exceed those returned)."
    )
    returned_observations: int = Field(
        ..., description="Number of observations actually returned after the per-concept cap."
    )


class CompanyFacts(BaseModel):
    """A bundle of several key financial concepts for a single company.

    Returned by get_company_facts. Holds one ConceptFacts per (taxonomy,
    concept) match found in SEC's companyfacts payload, plus the names that were
    requested but reported nowhere. Every observation carries the shared
    companyfacts source URL as its provenance.
    """

    cik: str = Field(..., description="Zero-padded 10-digit CIK.")
    entity_name: str | None = Field(None, description="Company name as reported by SEC.")
    requested_concepts: list[str] = Field(
        ..., description="Concept names requested (the default key set when none were given)."
    )
    concepts: list[ConceptFacts] = Field(
        ..., description="Matched concepts, one entry per (taxonomy, concept) found."
    )
    missing_concepts: list[str] = Field(
        ..., description="Requested concepts not reported under any taxonomy."
    )
    source_url: str = Field(..., description="SEC companyfacts API URL this bundle was built from.")


class ConceptSummary(BaseModel):
    """A single concept a company has reported, without its observations.

    One row of a discovery listing: which taxonomy and tag it is, its label and
    the units it was reported in, and how many distinct observations exist after
    dedup. No values are included — use get_financial_concept or
    get_company_facts to fetch the actual time series.
    """

    taxonomy: str = Field(
        ..., description="XBRL taxonomy the concept was found under, e.g. 'us-gaap'."
    )
    concept: str = Field(..., description="XBRL tag / concept name, e.g. 'NetIncomeLoss'.")
    label: str | None = Field(None, description="Human-readable concept label, if provided.")
    units: list[str] = Field(..., description="Units the concept was reported in, e.g. ['USD'].")
    observation_count: int = Field(
        ..., description="Distinct observations available after dedup across all periods and units."
    )


class ConceptList(BaseModel):
    """The concepts a company has reported, for discovery.

    Returned by list_concepts. Lists the (taxonomy, concept) pairs present in
    SEC's companyfacts payload, narrowed by the optional taxonomy and search
    filters, ordered most-reported-first. `total_concepts` counts every concept
    matching the filters before the limit; `returned_concepts` counts those
    actually returned, and `truncated` is True when the limit dropped some.
    """

    cik: str = Field(..., description="Zero-padded 10-digit CIK.")
    entity_name: str | None = Field(None, description="Company name as reported by SEC.")
    taxonomy: str | None = Field(
        None, description="Taxonomy filter applied, or None when all taxonomies were listed."
    )
    search: str | None = Field(
        None, description="Case-insensitive substring filter applied to tag/label, or None."
    )
    concepts: list[ConceptSummary] = Field(
        ..., description="Matched concepts, most-reported-first, after filters and limit."
    )
    total_concepts: int = Field(
        ..., description="Concepts matching the filters before the limit (may exceed returned)."
    )
    returned_concepts: int = Field(
        ..., description="Number of concepts actually returned after the limit cap."
    )
    truncated: bool = Field(
        ..., description="True when the limit dropped concepts beyond those returned."
    )
    source_url: str = Field(
        ..., description="SEC companyfacts API URL this listing was built from."
    )


class Filing(BaseModel):
    """A single filing from a company's submission history, with its links.

    The filing is its own provenance: the accession number, form type, and filed
    date identify it, and the archive URLs point at the index page and primary
    document. No filing bodies are fetched or returned.
    """

    form: str = Field(..., description="Filing / form type, e.g. '10-K', '10-Q', '8-K'.")
    filing_date: date = Field(..., description="Date the filing was filed with SEC (ISO).")
    report_date: date | None = Field(
        None, description="Period-of-report date (ISO), when SEC reports one."
    )
    accession: str = Field(..., description="Accession number, e.g. '0000320193-23-000106'.")
    primary_document: str | None = Field(
        None, description="Filename of the filing's primary document, when present."
    )
    primary_doc_description: str | None = Field(
        None, description="SEC's description of the primary document, when present."
    )
    url: str = Field(..., description="EDGAR archive URL of the filing's index page.")
    document_url: str | None = Field(
        None, description="EDGAR archive URL of the primary document, when one is known."
    )


class FilingList(BaseModel):
    """A capped, most-recent-first slice of a company's filing history.

    Returned by list_filings. Holds the filings from the submissions feed's
    `recent` arrays, optionally narrowed to one form type. `total_filings` counts
    every filing matching the form filter before the limit; `returned_filings`
    counts those actually returned.
    """

    cik: str = Field(..., description="Zero-padded 10-digit CIK.")
    entity_name: str | None = Field(None, description="Company name as reported by SEC.")
    form_type: str | None = Field(
        None, description="Form-type filter applied, or None when all forms were returned."
    )
    filings: list[Filing] = Field(
        ..., description="Filings, most-recent-first, after the form filter and limit."
    )
    total_filings: int = Field(
        ...,
        description=(
            "Filings matching the form filter within the most-recent submissions window, "
            "before the limit (may exceed returned). Not a company's lifetime total — see "
            "more_available."
        ),
    )
    returned_filings: int = Field(
        ..., description="Number of filings actually returned after the limit cap."
    )
    more_available: bool = Field(
        ...,
        description=(
            "True when SEC reports older filings beyond the recent window (in filings.files) "
            "that this tool does not fetch, so the list and total_filings are partial."
        ),
    )
    source_url: str = Field(..., description="SEC submissions API URL this list was built from.")
