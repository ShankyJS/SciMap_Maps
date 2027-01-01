# Daily termination candidate operations

Secrets, manual runs, staging publication, pointer rollback, failure alerts, and
week replay are in [daily-terminations-runbook.md](daily-terminations-runbook.md).

`run_daily_terminations.py` connects source capture → enforced scientific validation
→ complete release generation → optional immutable publication → latest-validated
selection. Default execution is local only. `--publish` enables publication.
`--historical` always suppresses latest selection. No daily command writes
`website-release.json`; exact dataset approval and website selection remain separate.

Every stage has a log and `daily-report.json`. Failure blocks downstream stages.
With `--notify`, the orchestrator posts actionable failures and the test-build
notice for runs without `--publish` to the existing #scimap-alerts webhook.
Warnings stay in the run diagnostics; a published candidate's only review
notice is the Slack review card described in the runbook. Messages identify the
stage/release and link to the run, without copying raw stage diagnostics. Only publication/selection children
receive R2 credentials from the orchestrator, which ignores inherited AWS
credentials. Webhook values are never printed or passed to children. SIGTERM
becomes an interruption and retains a failed report. A hard kill cannot
guarantee a Slack notification or private diagnostics archive. The public
Actions artifact contains only the scientific projection; use the runbook to
retrieve the original reports from restricted records.

## Local execution

From the analysis feature checkout, with the pinned R environment and the website
Python/geospatial/Tippecanoe dependencies installed:

```sh
python scripts/run_daily_terminations.py \
  --as-of 2026-10-26 --scimap ../scimap \
  --source-snapshot /approved/snapshot \
  --source-baseline data --reference-output output \
  --county-commute /approved/county_commute_NIH.csv \
  --district-commute /approved/home_119_workTR.csv \
  --output /new/run-directory
```

Omit `--source-snapshot` for fresh Grant Witness capture with bounded retries.
Use a new output directory/release ID on every attempt. Do not infer source
freshness from retrieval time or treat an unchanged NSF feed as stale solely
because its most recent event is old. Per-agency event dates and change flags
remain in the scientific report/manifest. Final operating thresholds require team
agreement; no invented expiry or automatic retirement is enabled.

## Grant comparison for release review (S01 §§5–7; T06, T08, T10)

`/review/<candidate-release-id>` can read `grant_diff` (schema version 1) in the
candidate's immutable `terminations/releases/<candidate-release-id>/manifest.json`.
This is additive; `review_summary` still has its previous meaning and shape.
The daily publisher reads `https://scienceimpacts.org/termination-selection.json`
before publication, matching the live `/grants` site. Before sending a production
card, it rechecks the live release ID and digest and verifies both public grant tables. It verifies the
selected manifest and its organization downloads by SHA-256. Neither the
separate `website-release.json` rollback/test marker nor `latest-validated`
is a fallback. Brief network failures are retried. For caught read or comparison
errors, the private run log names the affected part and exception type.
Daily `--publish` runs compare automatically. Local builds and historical
uploads preserve the builder manifest and skip live comparison unless you pass
`--compare-live`. This flag alone does not upload or change pointers. See [daily review configuration](daily-terminations-runbook.md#enable-daily-slack-review-cards).

**At website cutover:** update `PUBLIC_SELECTION` in `scripts/termination_grant_diff.py`
and its selection test together with production `VITE_TERMINATION_SELECTION_URL`.
Confirm both resolve the same release ID and manifest hash before building the
next candidate. An existing comparison always names its original baseline.

- `totals.before` and `totals.after` use the respective release's verified
  organization tables at its reporting week. `NIH`, `NSF`, and `combined` each
  have `current` and `cumulative` values (`grants`, `dollars`). These are the
  published organization totals, the same numbers the live site shows. They
  count records, including NIH subawards, so they are not a sum of the changed
  grants and are not reconciled against the rows. Combined grants equal NIH plus
  NSF. Combined dollars may differ from NIH plus NSF by one cent, because each
  is rounded separately. Dollars are USD decimal strings. An unavailable side or
  agency is `null`, distinct from a verified zero.
- `counts` covers each changed `(agency, grant_id)` once. The rows are a JSON array
  in `tables/grant_changes.json`, declared as `artifacts.tables.grant_changes`
  with `path`, `bytes` and `sha256`. The review page and review senders
  fetch and verify the table; `/grants` does not need it. NIH records match
  `(grant_id, subgrant_id)`; NSF events match `(grant_id, date_status)`. A
  restoration that adds an NSF event or changes a NIH date modifies the grant;
  it does not insert a second grant. Insertions/deletions describe membership
  in these release inputs, not awards issued or cancelled. Each item carries
  before/after institution and impact, plus changed fields by composite record.
  Source status labels are separate from Current and Cumulative membership
  at the release cutoff. Current is a subset of Cumulative.
- `status: not_available` has a reason code, null `counts` and no
  `grant_changes` entry.
  This includes a selected release without a verified grant snapshot. Verified
  totals can still be shown independently. A complete comparison with no
  changes has zero counts and an empty array in `grant_changes.json`.

Slack review requests include `sources.changes` with the verified public
manifest’s `as_of` date and the modified, added and removed grant counts.
`spendingUpdated` counts modified grants with a `spent_at_disruption` change
once, even when multiple subawards changed. Unknown spending detail omits
that field. An unavailable or later public cutoff omits the summary without
relaxing the existing comparison checks.

The comparison is public, like the rest of the release. If the candidate
snapshot fails validation, publication can proceed without either grant table,
but an enabled production review fails rather than sending an incomplete card.
Otherwise the publisher includes `tables/grant_review.json`, declared in the
manifest as `artifacts.tables.grant_review`, so the existing publisher uploads
and verifies it. The next run uses the selected release's copy as its baseline
after checking its SHA-256. It holds only the fields listed in `FIELDS` in
`scripts/termination_grant_diff.py`. Never add raw source columns, run
diagnostics or the private county input.

### First comparison

The release selected when this was added,
`2026-10-23-s01-reviewed-20261118-guam-local`, is immutable and has no grant
snapshot. Its review fields are committed in `scripts/baselines/` and pinned in
`LEGACY_BASELINE` to that release ID, its manifest SHA-256 and the file's own
SHA-256. They come from a rerun of the original code and inputs whose cleaned
NIH and NSF files match the hashes in that release's scientific report. Any
other release without a snapshot gives totals but no grant comparison. Remove
the file and the pin once a release with a snapshot is live and rollback to the
October release is no longer needed.

## Workflow setup and enablement

This section covers the `daily` target. The [staging target](staging-candidate.md) has separate prerequisites and storage.

The workflow runs on GitHub-hosted `ubuntu-latest`.
A Cloudflare Cron Trigger dispatches the same workflow as a manual operator
(see [daily runbook](daily-terminations-runbook.md)). Both daily paths require
`SCIMAP_RUNTIME_READY=true`, which means the team accepts GitHub-hosted runs.

The workflow installs and caches R matching `r-version.txt`, every package in
`r-packages.lock.csv`, Python 3.12, pandas 2.2.3, geopandas 1.1.0, Tippecanoe
2.79.0, and AWS CLI 2.40.0. It fetches `home_119_workTR.csv` from
public OSF and `county_commute_NIH.csv` from private R2 bucket
`scimap-private-inputs` at key `inputs/county_commute_NIH.csv`. That bucket has
no public access and no custom domain. The approved county object is already
stored there and is not in the public `scimap-data` bucket. The fetch step
checks the locked SHA-256 values. The runbook lists the GitHub secrets and
variables the admin must set. The first manual run is the memory and time
check. Hosted-runner memory and time were not measured here.

The workflow requires Tippecanoe 2.79.0, AWS CLI v2 with `s3api put-object
--if-none-match` and `s3api list-objects-v2 --no-paginate`. The publisher
and private receipt writer use the existing AWS CLI-compatible transport, with
a bounded upload pool for the publisher. Input fetches and pointer selection
use the installed AWS CLI with R2 credentials and `--region auto`.

Configure the `scimap-candidates` GitHub environment with the existing R2 access
and Slack webhook secrets: `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
`SCIMAP_ALERT_WEBHOOK_URL`. The workflow passes those R2 secrets through as
`R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`, and reads `R2_ENDPOINT` from
the environment variables. Configure suitable environment reviewers before enabling
publication. No secret or repository access policy is changed by this PR.
The workflow records the analysis revision through checkout and pins the website
revision explicitly. Update that pin through review when website tooling changes.
Cloudflare owns the schedule; the UTC cutoff date is recorded per run.
The concurrency group serializes publishers and does not cancel an active upload.
The old website updater is not activated or modified here.

Before enabling automated daily runs:

1. Assign a primary operations owner and backup, confirm source freshness,
   unmatched-location and retention rules, and agree the proposed schedule.
2. Run the first manual hosted workflow with `publish` false. Review scientific and geometry warnings, and confirm memory and time fit.
3. Demonstrate a builder failure, stage-specific alert and corrected rerun.
4. Verify an [upload-only release](daily-terminations-runbook.md#staging-release-only).
   Latest selection is separate from website approval.
5. Review [website selection and rollback](daily-terminations-runbook.md#promote-and-roll-back)
   and complete the [isolated Slack publication rehearsal](staging-termination-publish.md#live-rehearsal-checkpoints-pending)
   before production cutover.
6. Enable the Cloudflare trigger only after acceptance and observe successful scheduled runs.

An upload/pointer timeout is uncertain. Inspect saved records and current objects
before retrying; never reuse the same immutable release ID or blindly replay a
pointer write. No cleanup deletes releases automatically.
