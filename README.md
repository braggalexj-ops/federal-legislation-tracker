# Federal Legislation Tracker

An incremental U.S. federal legislation data collector for the morning Prague-time ChatGPT briefing.

## Quick start (GitHub)

1. Confirm that the repository is yours and that the intended visibility is correct. Legislative records are public information; the API credential must never be made public.
2. Upload the contents of this package to the root of your repository, including the hidden `.github/workflows/daily.yml` and `.gitignore`. Do not upload the ZIP itself. If using Git from your computer, extract the ZIP, then copy its contents into the cloned repository, commit, and push.
3. In **Settings → Secrets and variables → Actions**, confirm that the repository secret is called `CONGRESS_API_KEY`. Use a newly regenerated credential if the previous key was exposed. Do not paste it into files, workflow text, or issue comments.
4. Open **Actions → Federal legislation data** to inspect the automatic initial run, or select **Run workflow** on the default branch to start manually. If Actions are disabled, enable them if you wish to proceed.
5. Inspect the test, collection, and commit steps. After the run, open `data/latest.md` and `data/latest.json`. Confirm the generation time, source counts and pending records. A workflow warning means coverage is partial; all listing queries failing will mark the run failed after publishing diagnostic data. If the automated commit is denied, review repository Actions permissions and branch protections; do not disable protections merely to make this run.
6. Once a successful real run is verified, connect the existing ChatGPT scheduled briefing to the repository feed. Confirm whether scheduled runs can read the repository. Do not change the current briefing until the data is accessible and fresh.

## Design

- GitHub Actions collects at **00:05, 02:05 and 04:05 Europe/Prague** (timezone-aware cron). The staggered, serialized sweeps monitor daily changes ahead of the unchanged 07:00 briefing, without increasing the per-run API budget. Historical detail collection is opt-in via **Actions → Run workflow → mode: backfill**. Scheduled and push runs default to daily mode. GitHub can delay scheduled jobs; this is not a delivery guarantee.
- Congress.gov API is queried using update-date windows and paginated results, across the current and previous Congress (and any additional Congress needed for a prolonged catch-up).
- All eight bill/resolution types are accepted: HR, S, HJRES, SJRES, HCONRES, SCONRES, HRES, SRES. No topic, party or prominence filters.
- A seven-day lookback and last complete listing checkpoint help recover late updates and missed runs. A persistent retry queue retains partially enriched records.
- Daily mode queries the same broad listing window but enriches only the daily target: recent action/introduction dates (48-hour Eastern calendar-date buffer), API updates after the last complete listing checkpoint, new/changed listings, uncertain active-Congress dates and persisted daily retries. Older detail records remain in the historical backfill queue. This is not a guarantee of complete monitoring of every congressional action.
- All successful listing results are saved in the report before detail coverage is assessed. A listing title and latest action are usable even when full detail is pending; the active Congress and most recent action dates are prioritized.
- Unchanged API update fingerprints reuse previously complete records. Pending, missing-timestamp or changed records are retried. Network requests run in bounded batches of six, sharing the request budget; SQLite writes remain serial.
- Bill detail, full action history, official CRS summaries, linked amendment metadata, and published text versions are collected. GovInfo bill-status XML is attempted as a fallback when a known bill's Congress.gov detail is inaccessible.
- SQLite stores encountered bill metadata, raw action event information, stable event IDs and the retry queue; it is **incremental**, not a complete historical database of every bill as of the first run.
- Each successful collection step commits snapshots to the repository; the JSON includes newly observed events and a rolling seven-day discovery feed. Read and deduplicate using event IDs, not bill numbers alone. The Markdown file provides an easier human reading view. The version 3 JSON distinguishes date-based recent activity, historical catch-up, undated discoveries and administrative summary updates; date-only official actions cannot establish a precise 24-hour window.
- API credentials are injected only via GitHub repository secret. Requests authenticate using the `X-Api-Key` header, automatic redirects are disallowed, and secret values are removed from API responses before persistence. The workflow never prints the credential.
- Limits: at most 3,400 requests per run and 45 minutes of API work. This leaves headroom for the documented default hourly rate limit. Rate limiting stops further collection and preserves queued records.

## Data contract

| File | Purpose |
|---|---|
| `collector.py` | Discovery, enrichment, pagination, persistence and report generation |
| `tests/test_collector.py` | Offline regression tests using synthetic records |
| `.github/workflows/daily.yml` | Scheduled and manual GitHub Actions job |
| `data/legislation.sqlite` | Incremental persistent state, created in the first real run |
| `data/latest.json` | Machine-readable report with generation timestamp, coverage, bills, recent events and unresolved records |
| `data/latest.md` | Human-readable event register and official summary excerpts |

For integration: retrieve the latest JSON and check its `generated_at`. Treat a stale file, missing feed, unsuccessful listing query or unresolved records as a source limitation. Check `daily_scope_coverage` (target, complete, cached, daily pending, and historical backfill pending), `coverage_by_congress` (especially `identified_with_complete_details / identified_in_window` for the active Congress), `listing_records`, `detail_status`, `completed_at` and the current-day/older event classification. Never confuse listing coverage with complete endpoint coverage. The daily readiness warning uses a proposed 95% daily-target detail threshold; the original broader seven-day coverage remains reported separately and is not waived. Neither denominator establishes exhaustive coverage. A full historical backfill is no longer necessary before useful daily monitoring, but independent verification and multiple live tests still are. Use the rolling `recent_events` field for catch-up; suppress already reported stable event IDs and consolidate equivalent events discovered in the old briefing. The `bills` mapping is keyed by Congress/type/number. `previous_observed_action` means the preceding **observed snapshot**, not necessarily the immediate prior action in chronological legislative history. A new text version or amendment record is not necessarily a substantive change or adopted amendment. Cross-check official calendars for upcoming votes, voting records for roll-call totals, public laws for enactment and prior/new text for policy changes.

## Testing locally without an API key

Requires Python 3.10+ (workflow uses 3.12); standard library only.
```bash
python -m unittest discover -s tests -v
```

A local live run requires securely setting a fresh `CONGRESS_API_KEY` environment variable in your own shell.
```bash
python collector.py
```

## Scope and remaining work

This is a first deployable version, **not an audited exhaustive database**. GovInfo fallback does not independently enumerate every bill; no independent full legislative-text diff, individual amendment action-history ingest, vote totals or calendar ingest is implemented yet. Newly introduced measures may lack CRS summaries. The existing ChatGPT automation should continue its official Daily Digest, House/Senate calendars and voting record checks. The collector records source gaps and should never be treated as proof of inactivity when retrieval fails.

Version 3 has been tested offline against synthetic fixtures including priority, caching, retry persistence, listing-only coverage and deduplication. The initial live run confirmed connectivity but processed no active-Congress details. Validate new live runs and independently reconcile official floor activity before switching the briefing. The feed links official House and Senate resources; it does not automatically reconcile their records. Any source-specific schema discrepancies must be fixed before relying on it for coverage. GitHub storage grows as the database and snapshot history accumulate; review repository size and Actions usage periodically.

Official documentation:
- Congress.gov API: https://github.com/LibraryOfCongress/api.congress.gov
- Bill endpoints: https://github.com/LibraryOfCongress/api.congress.gov/blob/main/Documentation/BillEndpoint.md
- GovInfo bulk data: https://www.govinfo.gov/bulkdata/
- GitHub Actions syntax: https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax
