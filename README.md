# aej-dlt

Analytics Engineering Jobs source data -> BigQuery via
[`dlt`](https://dlthub.com/), scheduled on [Modal](https://modal.com/).

The repository-content pipeline loads raw source content from
[`kingfink/analytics-engineering-jobs`](https://github.com/kingfink/analytics-engineering-jobs).
Markdown extraction comes from the shared
[`tailor-made-dlt-sources`](https://github.com/kingfink/dlt-sources) package, so
this repo only owns the Analytics Engineering Jobs resource globs, BigQuery
destination wiring, and Modal runtime.

The same scheduled sync also loads verified Netlify form submissions through the reusable `tailor-made-dlt-sources` Netlify source. It fetches the complete source on every run and uses dlt `merge` loading keyed by `submission_id`, so retries and backfills are idempotent while submissions previously observed in the warehouse are retained if they are later deleted from Netlify.

It also loads AEJ newsletter broadcast content (subject, `sent_at`, HTML, and plain text) through the reusable `tailor-made-dlt-sources` Resend source, keyed by `broadcast_id` with dlt `merge` loading. Every run lists all sent broadcasts and fetches each one's detail, so the first run backfills available newsletters and reruns pick up new broadcasts and content edits without duplicating rows. Join to `resend_wh_emails` on `broadcast_id` to connect newsletter content to its delivery and click events.

It also loads Stripe through dlt's verified `stripe_analytics` source, vendored in `aej_dlt/stripe_analytics/`. Into the `stripe` dataset, `incremental_stripe_source` loads the immutable `BalanceTransaction` and `Event` objects incrementally on `created`, keyed by `id`: the first run backfills everything Stripe returns (Stripe keeps events for about 30 days) and reruns append only newer records. Stripe objects have no `updated` field, so the mutable `Account`, `Charge`, `Coupon`, `Customer`, `Dispute`, `Invoice`, `PaymentIntent`, `Payout`, `Price`, `Product`, `Refund` and `Subscription` tables are replaced with their current state on every run (subscriptions of every status). The endpoint lists are `SNAPSHOT_ENDPOINTS` and `INCREMENTAL_ENDPOINTS` in `aej_dlt/stripe_data.py`.

A separate daily function, `sync_daily`, persists Google Search Console URL Inspection snapshots (see [URL Inspection](#url-inspection)). The native GSC performance export is unchanged.

The repository-content pipeline currently loads `jobs` and `organizations`. Both tables use the
same row shape:

- `file_path`
- `frontmatter` as a BigQuery JSON column
- `content` as everything after the frontmatter block
- `created_at` from the oldest git history entry for the file
- `modified_at` from the newest git history entry for the file
- `modified_at_cursor` as an internal incremental cursor

Provider or filesystem mtimes are intentionally ignored because fresh clones
would make checkout time look like content change time.

## Public visibility

This repository is public for source visibility only. It is not maintained as a
community project and is not accepting outside contributions, pull requests,
issues, or support requests. No license is provided.

## Local dev

Prereqs:

- `uv`
- BigQuery destination configuration for your own project and dataset
- A Netlify personal access token with access to the Analytics Engineering Jobs site
- A Resend `full_access` API key with access to the AEJ newsletter broadcasts
- A restricted, read-only Stripe API key

```bash
uv sync --extra dev
```

Set destination configuration in the environment, then point the local runner at
a checkout of the source repo:

```bash
export BIGQUERY_PROJECT=<gcp-project-id>
export BIGQUERY_DATASET=aej_dev_$USER
export BIGQUERY_LOCATION=US
export NETLIFY_ACCESS_TOKEN=<token>
export NETLIFY_SITE_ID=1d2ea845-1f9e-4500-a8ac-49452e817418
export RESEND_API_KEY=<key>
export STRIPE_API_KEY=<restricted-read-only-key>

uv run python modal_app.py --repo-root /path/to/analytics-engineering-jobs
uv run python modal_app.py --repo-root /path/to/analytics-engineering-jobs --full-refresh
```

Authenticate locally with Application Default Credentials or
`GOOGLE_APPLICATION_CREDENTIALS`.

The sync uses `file_path` as the primary key, git-derived `modified_at_cursor`
as the incremental cursor, and dlt `merge` write disposition. Deletions are not
hard-deleted in v1.

## Modal

The Modal app's `sync` function combines `aej-dlt-bq-sync` for GitHub source-repo access, BigQuery destination configuration, and BigQuery service account credentials with `aej-dlt-netlify` for `NETLIFY_ACCESS_TOKEN` and `NETLIFY_SITE_ID`, `aej-dlt-resend` for `RESEND_API_KEY`, `aej-dlt-stripe` for `STRIPE_API_KEY`, and `aej-dlt-healthchecks` for `HEALTHCHECKS_PING_URL`.

```bash
uv run modal deploy modal_app.py
uv run modal run modal_app.py::sync
uv run modal run modal_app.py::sync --full-refresh
```

The scheduled function runs at 05:45, 11:45, 17:45, and 23:45 UTC, shortly before the production dbt schedule. It clones the source repository fresh so git-derived content timestamps are stable, then runs the repository-content, Netlify, Resend, and Stripe pipelines.

## URL Inspection

`sync_daily` in `modal_app.py` runs daily at 06:30 UTC, for loads that need only one run a day; add new ones to `_sync_daily_all`. URL Inspection is one: it inspects the canonical URL of every `active` job in the deployed jobs feed plus the important landing pages from the sitemap, using the reusable `google_search_console` source from `tailor-made-dlt-sources`, and loads `google_search_console.url_inspections` in the existing BigQuery destination.

- **Grain and key:** one row per property, URL and UTC snapshot date (`site_url`, `inspection_url`, `snapshot_date`), loaded with dlt `merge`. A same-day rerun overwrites that day's row; earlier days stay. `inspected_at` is the actual inspection time and dlt's `_dlt_load_id` the load time.
- **Current observations only:** Search Console exposes no past inspections, so there is no backfill; history starts at the first run. The pipeline never requests indexing.
- **Failures:** each URL is inspected separately. A failed request (auth, quota, exhausted retries) writes no row, so it is never mistaken for an unindexed page. After rate limiting the rest of the run is recorded as not attempted. A same-day rerun fills in missing URLs.
- **Run health:** the healthchecks ping body reports `expected`, `successful` and `failed` counts plus the first failing URLs. The run raises, and pings `/fail`, only when no URL was inspected. Set `DAILY_HEALTHCHECKS_PING_URL` to give `sync_daily` its own check (period 1 day); if unset it pings `HEALTHCHECKS_PING_URL`.

Configuration (environment; defaults in `aej_dlt/url_inspection.py`):

| Variable | Default / purpose |
| --- | --- |
| `GSC_CLIENT_ID`, `GSC_CLIENT_SECRET`, `GSC_REFRESH_TOKEN` | OAuth credentials of a user with access to the property, in the `aej-dlt-gsc` Modal secret (required). |
| `GSC_SITE_URL` | `sc-domain:analyticsengineeringjobs.com` |
| `URL_INSPECTION_JOBS_FEED_URL` | `https://analyticsengineeringjobs.com/jobs.json` (JSON array; `page_url` where `active` is true) |
| `URL_INSPECTION_SITEMAP_URL` | `https://analyticsengineeringjobs.com/sitemap.xml` |
| `URL_INSPECTION_LANDING_PAGES` | `/,/jobs/,/landing-pages/*`: sitemap paths, exact or with a trailing `*` for a prefix. `/jobs/*` and `/organizations/*` are never matched by prefixes. |
| `URL_INSPECTION_BIGQUERY_DATASET` | `google_search_console` |

Deploy after the pinned `tailor-made-dlt-sources` release is in `pyproject.toml`: create the `aej-dlt-gsc` secret, `uv run modal deploy modal_app.py`, then `uv run modal run modal_app.py::sync_daily` for the initial load, before validating dbt models.

## Monitoring

Modal emails the workspace when a scheduled run crashes. That covers loud failures but not a cron that quietly stops firing or a run that hangs, so the scheduled function also pings [healthchecks.io](https://healthchecks.io/).

Set `HEALTHCHECKS_PING_URL` in the `aej-dlt-healthchecks` Modal secret to the check's ping URL. The secret is declared with `required_keys`, matching `aej-dbt`, so a missing key fails the deploy instead of the next scheduled run. The run pings `/start` on entry, the base URL on success, and `/fail` with the traceback on failure. Per-pipeline load info is sent as the success ping body, so the healthchecks.io UI shows which pipeline loaded what without opening Modal logs.

Configure the check with a period of 6 hours and a grace time of 1 hour to match the cron and the function's 3600s timeout.

Pings are best effort: transport errors are logged and swallowed so a healthchecks.io outage cannot fail a sync. When `HEALTHCHECKS_PING_URL` is unset the pings are skipped entirely, which is why local runs and CI stay off the network.

Not covered: a run that succeeds while loading zero rows. That needs a row-count assertion on the dlt `LoadInfo`.

## Layout

| Path | What it does |
| --- | --- |
| `tailor_made_dlt_sources.git_repo_markdown_files` | Shared markdown filesystem source and git timestamp extraction. |
| `aej_dlt/sync_bigquery.py` | Builds the AEJ markdown resources and runs the BigQuery dlt pipeline. |
| `aej_dlt/netlify_forms.py` | Configures the AEJ BigQuery pipeline around the reusable Netlify Forms source. |
| `aej_dlt/resend_broadcasts.py` | Configures the AEJ BigQuery pipeline around the reusable Resend broadcasts source. |
| `aej_dlt/stripe_data.py` | Configures the AEJ BigQuery pipeline around the vendored Stripe source. |
| `aej_dlt/stripe_analytics/` | dlt verified Stripe source, vendored from `dlt-hub/verified-sources`. |
| `aej_dlt/url_inspection.py` | Selects URLs from the jobs feed and sitemap and loads daily URL Inspection snapshots. |
| `aej_dlt/healthcheck.py` | Wraps the scheduled run in healthchecks.io start/success/fail pings. |
| `modal_app.py` | Modal app, cron entry point, and local CLI wrapper. |
| `tests/` | Pipeline, Modal entrypoint, packaging, and CI contract tests. |
