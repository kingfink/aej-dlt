"""Tests for AEJ's Stripe BigQuery pipeline."""

from __future__ import annotations

import pytest

from aej_dlt import stripe_data
from aej_dlt.stripe_analytics import helpers, incremental_stripe_source, stripe_source
from aej_dlt.stripe_data import sync_stripe


@pytest.fixture(autouse=True)
def env(monkeypatch) -> None:
    monkeypatch.setenv("BIGQUERY_PROJECT", "warehouse-project")
    monkeypatch.setenv("STRIPE_API_KEY", "rk_test_secret")


def run_sync(dlt, **kwargs):
    calls = []
    load_info = sync_stripe(
        dlt_module=dlt,
        snapshot_source_factory=lambda **kw: calls.append(("snapshot", kw)) or "snap",
        incremental_source_factory=lambda **kw: calls.append(("incremental", kw)) or "inc",
        **kwargs,
    )
    return load_info, calls


def test_sync_loads_snapshot_and_incremental_sources_into_stripe_dataset() -> None:
    dlt = FakeDlt()

    load_info, calls = run_sync(dlt)

    assert load_info == "loaded"
    assert dlt.pipeline_call == {
        "pipeline_name": "aej_stripe",
        "destination": "bigquery",
        "dataset_name": "stripe",
    }
    key = "rk_test_secret"
    assert calls == [
        ("snapshot", {"endpoints": stripe_data.SNAPSHOT_ENDPOINTS, "stripe_secret_key": key}),
        ("incremental", {"endpoints": stripe_data.INCREMENTAL_ENDPOINTS, "stripe_secret_key": key}),
    ]
    assert dlt.pipeline_instance.run_call == {
        "data": ["snap", "inc"],
        "loader_file_format": "jsonl",
    }


def test_sync_honors_dataset_override_and_full_refresh(monkeypatch) -> None:
    monkeypatch.setenv("STRIPE_BIGQUERY_DATASET", "stripe_dev")
    dlt = FakeDlt()

    run_sync(dlt, full_refresh=True)

    assert dlt.pipeline_call["dataset_name"] == "stripe_dev"
    assert dlt.pipeline_instance.run_call["refresh"] == "drop_data"


def test_sync_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("STRIPE_API_KEY")

    with pytest.raises(Exception, match="STRIPE_API_KEY"):
        sync_stripe(dlt_module=FakeDlt())


def test_endpoints_are_stripe_list_resources() -> None:
    import stripe

    for name in (*stripe_data.SNAPSHOT_ENDPOINTS, *stripe_data.INCREMENTAL_ENDPOINTS):
        assert callable(getattr(getattr(stripe, name), "list", None)), name


def test_snapshot_replaces_and_incremental_appends_by_id() -> None:
    snapshot = stripe_source(endpoints=("Customer",), stripe_secret_key="k")
    incremental = incremental_stripe_source(endpoints=("Event",), stripe_secret_key="k")

    assert snapshot.resources["Customer"].write_disposition == "replace"
    assert incremental.resources["Event"].write_disposition == "append"
    assert incremental.resources["Event"].compute_table_schema()["columns"]["id"]["primary_key"]


def test_pagination_follows_has_more_and_raises_failures(monkeypatch) -> None:
    pages = [
        {"data": [{"id": "a"}, {"id": "b"}], "has_more": True},
        {"data": [{"id": "c"}], "has_more": False},
    ]
    cursors = []

    def fake_get(resource, start_date=None, end_date=None, **kwargs):
        cursors.append(kwargs["starting_after"])
        return pages.pop(0)

    monkeypatch.setattr(helpers, "stripe_get_data", fake_get)
    assert list(helpers.pagination("Customer")) == [[{"id": "a"}, {"id": "b"}], [{"id": "c"}]]
    assert cursors == [None, "b"]

    monkeypatch.setattr(helpers, "stripe_get_data", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        list(helpers.pagination("Customer"))


class FakePipeline:
    def __init__(self) -> None:
        self.run_call = None

    def run(self, data, *, loader_file_format, refresh=None):
        self.run_call = {"data": data, "loader_file_format": loader_file_format}
        if refresh:
            self.run_call["refresh"] = refresh
        return "loaded"


class FakeDlt:
    def __init__(self) -> None:
        self.config = {}
        self.pipeline_call = None
        self.pipeline_instance = FakePipeline()

    def pipeline(self, *, pipeline_name, destination, dataset_name):
        self.pipeline_call = {
            "pipeline_name": pipeline_name,
            "destination": destination,
            "dataset_name": dataset_name,
        }
        return self.pipeline_instance
