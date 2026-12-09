"""Load daily Google URL Inspection snapshots into AEJ's BigQuery destination.

Canonical URLs come from the deployed jobs feed (active jobs) and the sitemap
(important landing pages). The reusable ``google_search_console`` source
inspects them. Each URL is inspected on its own so one failed request is
counted and reported without aborting the run or becoming an "unindexed" row.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

from tailor_made_dlt_sources.google_search_console import google_search_console_source

from aej_dlt.sync_bigquery import (
    _normalize_bigquery_private_key_env,
    _required_env,
)

logger = logging.getLogger(__name__)

PIPELINE_NAME = "aej_google_search_console_url_inspection"
DEFAULT_DATASET = "google_search_console"
TABLE_NAME = "url_inspections"
PRIMARY_KEY = ["site_url", "inspection_url", "snapshot_date"]
JSON_COLUMNS = (
    "raw_response",
    "sitemap",
    "referring_urls",
    "rich_results_items",
    "amp_result",
    "mobile_usability_result",
)

DEFAULT_SITE_URL = "sc-domain:analyticsengineeringjobs.com"
DEFAULT_JOBS_FEED_URL = "https://analyticsengineeringjobs.com/jobs.json"
DEFAULT_SITEMAP_URL = "https://analyticsengineeringjobs.com/sitemap.xml"
# Exact paths, or a trailing ``*`` for a prefix.
DEFAULT_LANDING_PAGES = "/,/jobs/,/landing-pages/*"
# Prefix rules never match these; jobs come from the feed, so /jobs/* is not a landing page.
EXCLUDED_PREFIXES = ("/jobs/", "/organizations/")

SITE_URL_ENV = "GSC_SITE_URL"
JOBS_FEED_URL_ENV = "URL_INSPECTION_JOBS_FEED_URL"
SITEMAP_URL_ENV = "URL_INSPECTION_SITEMAP_URL"
LANDING_PAGES_ENV = "URL_INSPECTION_LANDING_PAGES"
DATASET_ENV = "URL_INSPECTION_BIGQUERY_DATASET"
CLIENT_ID_ENV = "GSC_CLIENT_ID"
CLIENT_SECRET_ENV = "GSC_CLIENT_SECRET"
REFRESH_TOKEN_ENV = "GSC_REFRESH_TOKEN"
MAX_FAILURE_LINES = 20


@dataclass
class InspectionReport:
    """Counts and failures for one run, for run-health reporting."""

    snapshot_date: str
    expected: int
    successful: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)
    load_info: object = None

    @property
    def failed(self) -> int:
        return len(self.failures)

    def summary(self) -> dict[str, str]:
        out = {
            "url_inspection": (
                f"snapshot_date={self.snapshot_date} expected={self.expected} "
                f"successful={self.successful} failed={self.failed}"
            ),
            "url_inspection_load": str(self.load_info),
        }
        for i, (url, error) in enumerate(self.failures[:MAX_FAILURE_LINES], 1):
            out[f"url_inspection_failure_{i}"] = f"{url} {error}"
        return out


def _fetch(url: str) -> bytes:
    request = Request(url, headers={"User-Agent": "aej-dlt"})
    with urlopen(request, timeout=30) as response:  # noqa: S310 - configured https URL
        return response.read()


def active_job_urls(jobs: list[dict], feed_url: str) -> list[str]:
    """Canonical ``page_url`` of every job whose ``active`` flag is true."""
    return [
        urljoin(feed_url, job["page_url"])
        for job in jobs
        if job.get("active") is True and job.get("page_url")
    ]


def landing_page_urls(sitemap_xml: bytes, rules: list[str]) -> list[str]:
    """Sitemap URLs matching ``rules`` (exact path, or prefix with trailing ``*``)."""
    root = ET.fromstring(sitemap_xml)
    if root.tag.endswith("sitemapindex"):
        raise ValueError("Sitemap index files are not supported; point at a urlset sitemap.")
    exact = {r for r in rules if not r.endswith("*")}
    prefixes = [r[:-1] for r in rules if r.endswith("*")]
    urls = []
    for loc in root.iter():
        if not loc.tag.endswith("}loc") and loc.tag != "loc":
            continue
        url = (loc.text or "").strip()
        path = urlparse(url).path or "/"
        if path in exact or (
            not path.startswith(EXCLUDED_PREFIXES) and any(path.startswith(p) for p in prefixes)
        ):
            urls.append(url)
    return urls


def select_urls(
    *,
    jobs_feed_url: str,
    sitemap_url: str,
    landing_page_rules: list[str],
    fetch=_fetch,
) -> list[str]:
    """Deduplicated active job and landing page URLs; fetch failures propagate."""
    jobs = json.loads(fetch(jobs_feed_url))
    urls = active_job_urls(jobs, jobs_feed_url)
    urls += landing_page_urls(fetch(sitemap_url), landing_page_rules)
    return list(dict.fromkeys(urls))


def inspect_urls(
    urls: list[str],
    *,
    site_url: str,
    snapshot_date: date,
    credentials: dict[str, str],
    source_factory=google_search_console_source,
) -> tuple[list[dict], InspectionReport]:
    """Inspect each URL separately, returning rows and a success/failure report.

    A failed request (auth, quota, exhausted retries) is recorded as a failure,
    never as an index verdict. After the source reports rate limiting the
    remaining URLs are recorded as not attempted rather than hammering the API.
    """
    report = InspectionReport(snapshot_date=snapshot_date.isoformat(), expected=len(urls))
    rows: list[dict] = []
    for index, url in enumerate(urls):
        status: dict = {}
        try:
            source = source_factory(
                site_url=site_url,
                urls=[url],
                snapshot_date=snapshot_date,
                status=status,
                **credentials,
            )
            result = list(source.resources[TABLE_NAME])
        except Exception as exc:
            logger.warning("URL inspection failed for %s: %s", url, type(exc).__name__)
            report.failures.append((url, f"{type(exc).__name__}: {str(exc)[:200]}"))
            continue
        if not result:
            reason = "rate limited after retries" if status.get("rate_limited_url") else "no result"
            report.failures.append((url, reason))
            if not status.get("rate_limited_url"):
                continue
            report.failures.extend((u, "not attempted after rate limit") for u in urls[index + 1 :])
            break
        rows.extend(result)
        report.successful += 1
    return rows, report


def sync_url_inspections(
    *,
    dlt_module=None,
    source_factory=google_search_console_source,
    fetch=_fetch,
    today: date | None = None,
) -> dict[str, str]:
    """Snapshot today's (UTC) URL Inspection state for deployed jobs and landing pages.

    Rows merge on property, URL and snapshot date, so same-day reruns overwrite
    that day's row and earlier days stay. Raises after loading the successful
    rows when no URL was inspected, so the failure is visible in run health.
    """
    dlt_module = dlt_module or importlib.import_module("dlt")
    _normalize_bigquery_private_key_env()
    project = _required_env("BIGQUERY_PROJECT")
    location = os.environ.get("BIGQUERY_LOCATION")
    credentials = {
        "client_id": _required_env(CLIENT_ID_ENV),
        "client_secret": _required_env(CLIENT_SECRET_ENV),
        "refresh_token": _required_env(REFRESH_TOKEN_ENV),
    }
    site_url = os.environ.get(SITE_URL_ENV, DEFAULT_SITE_URL)
    rules = [
        r.strip()
        for r in os.environ.get(LANDING_PAGES_ENV, DEFAULT_LANDING_PAGES).split(",")
        if r.strip()
    ]
    snapshot_date = today or datetime.now(UTC).date()

    urls = select_urls(
        jobs_feed_url=os.environ.get(JOBS_FEED_URL_ENV, DEFAULT_JOBS_FEED_URL),
        sitemap_url=os.environ.get(SITEMAP_URL_ENV, DEFAULT_SITEMAP_URL),
        landing_page_rules=rules,
        fetch=fetch,
    )
    rows, report = inspect_urls(
        urls,
        site_url=site_url,
        snapshot_date=snapshot_date,
        credentials=credentials,
        source_factory=source_factory,
    )

    if rows:
        dlt_module.config["destination.bigquery.project_id"] = project
        if location:
            dlt_module.config["destination.bigquery.location"] = location
        pipeline = dlt_module.pipeline(
            pipeline_name=PIPELINE_NAME,
            destination="bigquery",
            dataset_name=os.environ.get(DATASET_ENV, DEFAULT_DATASET),
        )
        resource = dlt_module.resource(
            rows,
            name=TABLE_NAME,
            write_disposition="merge",
            primary_key=PRIMARY_KEY,
            columns={c: {"data_type": "json"} for c in JSON_COLUMNS},
        )
        report.load_info = pipeline.run(resource, loader_file_format="jsonl")

    if not report.successful:
        raise RuntimeError(
            "No URL inspections succeeded: "
            + "; ".join(f"{k}={v}" for k, v in report.summary().items())
        )
    return report.summary()
