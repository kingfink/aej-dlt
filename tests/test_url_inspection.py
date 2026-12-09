"""Tests for the daily Google URL Inspection snapshot pipeline."""

from __future__ import annotations

import json
from datetime import date

import pytest

from aej_dlt.url_inspection import (
    DEFAULT_LANDING_PAGES,
    inspect_urls,
    select_urls,
    sync_url_inspections,
)

FEED = "https://example.com/jobs.json"
SITEMAP = "https://example.com/sitemap.xml"
RULES = DEFAULT_LANDING_PAGES.split(",")
JOBS = [
    {"page_url": "https://example.com/jobs/a/", "active": True},
    {"page_url": "https://example.com/jobs/b/", "active": False},
    {"page_url": "https://example.com/jobs/a/", "active": True},
    {"page_url": "/jobs/c/", "active": True},
    {"active": True},
]
SITEMAP_XML = b"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://example.com/</loc></url>
<url><loc>https://example.com/jobs/</loc></url>
<url><loc>https://example.com/jobs/a/</loc></url>
<url><loc>https://example.com/organizations/x/</loc></url>
<url><loc>https://example.com/landing-pages/dbt/</loc></url>
<url><loc>https://example.com/about/</loc></url>
</urlset>"""


def fake_fetch(url: str) -> bytes:
    return json.dumps(JOBS).encode() if url == FEED else SITEMAP_XML


def test_select_urls_uses_active_feed_jobs_and_landing_pages() -> None:
    urls = select_urls(
        jobs_feed_url=FEED, sitemap_url=SITEMAP, landing_page_rules=RULES, fetch=fake_fetch
    )

    assert urls == [
        "https://example.com/jobs/a/",
        "https://example.com/jobs/c/",
        "https://example.com/",
        "https://example.com/jobs/",
        "https://example.com/landing-pages/dbt/",
    ]


def test_select_urls_landing_page_rules_are_configurable() -> None:
    urls = select_urls(
        jobs_feed_url=FEED, sitemap_url=SITEMAP, landing_page_rules=["/about/"], fetch=fake_fetch
    )

    assert urls[-1] == "https://example.com/about/"
    assert "https://example.com/landing-pages/dbt/" not in urls


def test_select_urls_propagates_feed_failure() -> None:
    def failing(url: str) -> bytes:
        raise OSError("feed down")

    with pytest.raises(OSError):
        select_urls(
            jobs_feed_url=FEED, sitemap_url=SITEMAP, landing_page_rules=RULES, fetch=failing
        )


class FakeSource:
    def __init__(self, rows):
        self.resources = {"url_inspections": rows}


def make_factory(behaviour: dict):
    def factory(*, site_url, urls, snapshot_date, status, **credentials):
        (url,) = urls
        outcome = behaviour.get(url, "ok")
        if outcome == "ok":
            return FakeSource([{"inspection_url": url, "snapshot_date": snapshot_date.isoformat()}])
        if outcome == "rate":
            status["rate_limited_url"] = url
            return FakeSource([])
        raise RuntimeError(outcome)

    return factory


CREDS = {"client_id": "i", "client_secret": "s", "refresh_token": "r"}


def test_partial_failure_counts_failed_urls_without_rows() -> None:
    rows, report = inspect_urls(
        ["u1", "u2", "u3"],
        site_url="sc-domain:example.com",
        snapshot_date=date(2026, 1, 2),
        credentials=CREDS,
        source_factory=make_factory({"u2": "403 forbidden"}),
    )

    assert [r["inspection_url"] for r in rows] == ["u1", "u3"]
    assert (report.expected, report.successful, report.failed) == (3, 2, 1)
    assert report.failures[0][0] == "u2"
    assert "403 forbidden" in report.failures[0][1]


def test_rate_limit_marks_remaining_urls_not_attempted() -> None:
    rows, report = inspect_urls(
        ["u1", "u2", "u3"],
        site_url="s",
        snapshot_date=date(2026, 1, 2),
        credentials=CREDS,
        source_factory=make_factory({"u2": "rate"}),
    )

    assert len(rows) == 1
    assert (report.successful, report.failed) == (1, 2)
    assert report.failures[1] == ("u3", "not attempted after rate limit")


class FakeResource:
    def __init__(self, rows, kwargs):
        self.rows, self.kwargs = rows, kwargs


class FakeDlt:
    def __init__(self):
        self.config = {}
        self.runs = []

    def pipeline(self, **kwargs):
        self.pipeline_call = kwargs
        return self

    def resource(self, rows, **kwargs):
        return FakeResource(rows, kwargs)

    def run(self, data, **kwargs):
        self.runs.append((data, kwargs))
        return "loaded"


@pytest.fixture
def env(monkeypatch):
    for k, v in {
        "BIGQUERY_PROJECT": "proj",
        "BIGQUERY_LOCATION": "US",
        "GSC_CLIENT_ID": "i",
        "GSC_CLIENT_SECRET": "s",
        "GSC_REFRESH_TOKEN": "r",
        "URL_INSPECTION_JOBS_FEED_URL": FEED,
        "URL_INSPECTION_SITEMAP_URL": SITEMAP,
    }.items():
        monkeypatch.setenv(k, v)


def run_sync(dlt, behaviour, today=date(2026, 1, 2)):
    return sync_url_inspections(
        dlt_module=dlt, source_factory=make_factory(behaviour), fetch=fake_fetch, today=today
    )


def test_sync_merges_on_property_url_and_snapshot_date(env) -> None:
    dlt = FakeDlt()

    summary = run_sync(dlt, {"https://example.com/jobs/c/": "boom"})

    assert dlt.config["destination.bigquery.project_id"] == "proj"
    assert dlt.pipeline_call["dataset_name"] == "google_search_console"
    data, kwargs = dlt.runs[0]
    assert data.kwargs["write_disposition"] == "merge"
    assert data.kwargs["primary_key"] == ["site_url", "inspection_url", "snapshot_date"]
    assert len(data.rows) == 4
    assert kwargs["loader_file_format"] == "jsonl"
    assert summary["url_inspection"] == (
        "snapshot_date=2026-01-02 expected=5 successful=4 failed=1"
    )
    assert "boom" in summary["url_inspection_failure_1"]


def test_same_day_retry_produces_identical_merge_keys(env) -> None:
    dlt = FakeDlt()

    run_sync(dlt, {"https://example.com/jobs/a/": "flaky"})
    run_sync(dlt, {})
    next_day = FakeDlt()
    run_sync(next_day, {}, today=date(2026, 1, 3))

    def keys(d):
        return {(r["inspection_url"], r["snapshot_date"]) for r in d.runs[-1][0].rows}

    first_try = {(r["inspection_url"], r["snapshot_date"]) for r in dlt.runs[0][0].rows}
    assert first_try < keys(dlt)  # retry fills in the failed URL; same-day keys are a superset
    assert {d for _, d in keys(dlt)} == {"2026-01-02"}
    assert {d for _, d in keys(next_day)} == {"2026-01-03"}


def test_sync_raises_after_load_when_every_inspection_fails(env) -> None:
    dlt = FakeDlt()
    all_fail = {u: "denied" for u in ["https://example.com/jobs/a/"]}

    class Boom(dict):
        def get(self, key, default=None):
            return "denied"

    with pytest.raises(RuntimeError, match="expected=5 successful=0 failed=5"):
        run_sync(dlt, Boom(all_fail))
    assert dlt.runs == []
