"""HTTP layer for SEC EDGAR.

Owns the non-negotiable EDGAR access rules: descriptive ``User-Agent`` from the
``EDGAR_USER_AGENT`` env var, client-side 10 req/s rate limiting, exponential
backoff on 429/403, and response caching for the ticker map, submissions, and
XBRL facts. Built in a later session.
"""
