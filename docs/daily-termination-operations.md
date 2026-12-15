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
once before publication, matching the live `/grants` site. It verifies the
selected manifest and its organization downloads by SHA-256. Neither the
separate `website-release.json` rollback/test marker nor `latest-validated`
is a fallback. A local build does not fetch the public pointer or access private
storage, create a review snapshot, or advertise private file hashes.

**At website cutover:** update `PUBLIC_SELECTION` in `scripts/termination_grant_diff.py`
and its selection test together with production `VITE_TERMINATION_SELECTION_URL`.
Confirm both resolve the same release ID and manifest hash before building the
next candidate. An existing comparison always names its original baseline.

- `totals.before` and `totals.after` use the respective release's verified
  organization tables at its reporting week. `NIH`, `NSF`, and `combined` each
  have `current` and `cumulative` values (`grants`, `dollars`). These are the
  scientific counts, including the existing NIH subaward rules, not a sum of
  changed awards. Dollars are USD decimal strings. An unavailable side or
  agency is `null`, distinct from a verified zero.
- Public `counts` and private `grants` count each `(agency, grant_id)` once. NIH records match
  `(grant_id, subgrant_id)`; NSF events match `(grant_id, date_status)`. A
  restoration that adds an NSF event or changes a NIH date modifies the grant;
  it does not insert a second grant. Insertions/deletions describe membership
  in these release inputs, not awards issued or cancelled. Each item carries
  before/after institution and impact, plus changed fields by composite record.
  Source status labels are separate from Current and Cumulative membership
  at the release cutoff. Current is a subset of Cumulative.
- `status: not_available` has a reason code and null `counts` and `grants`.
  This includes a legacy selected release without its exact private grant
  snapshot. Verified totals can still be shown independently. A complete
  comparison with no changes has zero counts and an empty private grant list.
  Public `grants` is always null, including when `status` is `compared`.

On a publish run, only the allowlisted review fields are retained before
publication at `scimap-private-inputs/records/releases/<release-id>/grant-review-v1.json`,
using the same authority as the private upload receipt and a create-only write.
The manifest binds that input by SHA-256. A completed comparison also retains
`grant-diff-v1.json` alongside it, with the same summary plus the `grants` list.
Never copy these files to staging, public artifacts, or Slack.

### Legacy live selection

Only when the selected manifest predates `grant_diff`, an authorized custodian
can provision `grant-review-v1.json` at the same private create-only key above.
Use `termination_grant_diff.snapshot` with the original enforced run's cleaned
outputs, its `run-report.json` outputs hashes and the selected manifest's `as_of`
and `reporting_week`. Independently verify that run against the original release
and receipt, and hash the exact serialized snapshot bytes before upload. In the
protected `scimap-candidates` environment set `SCIMAP_LEGACY_GRANT_PIN` to
`{"schema_version":1,"candidate_release_id":"<live-id>","manifest_sha256":"<live-manifest-sha256>","snapshot_sha256":"<private-file-sha256>"}`.
Remove the pin after cutover. Missing originals or mismatched hashes mean no
comparison; defer rehearsal rather than regenerating from today's inputs.

### Private reviewer export

With existing authorized read-only records credentials (`R2_RECEIPTS_ACCESS_KEY_ID`,
`R2_RECEIPTS_SECRET_ACCESS_KEY`, production `R2_ENDPOINT`) on a private machine,
run `python3 scripts/export_grant_review.py <id> /private/path/review.json`.
It checks the published receipt, manifest, complete totals, details digest and
category counts, creates a new owner-only file and prints only its SHA-256.
The paired website must support local file import at `/review/<id>` before
rehearsal. Verify raw bytes against `grant_diff.details_sha256` before parsing;
require matching candidate ID, baseline ID and `baseline_manifest_sha256`,
version, totals and counts. The file is the manifest comparison without
`details_sha256`, with `grants` populated. Render in memory only; never upload,
log, cache or include rows in analytics. Anonymous visitors see aggregates only. See the
[staging review handoff](staging-termination-publish.md#staging-review-handoff)
for rehearsal without advancing either shared pointer.

## Workflow setup and enablement

The workflow is committed for review. It runs on GitHub-hosted `ubuntu-latest`.
This change does not register a runner. Scheduled execution remains off until
`SCIMAP_DAILY_ENABLED=true`. A manual run first requires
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
The schedule is proposed as 13:15 UTC; cutoff is the UTC date and recorded per run.
The concurrency group serializes publishers and does not cancel an active upload.
The old website updater is not activated or modified here.

Before setting either readiness/enablement flag:

1. Assign a primary operations owner and backup, confirm source freshness,
   unmatched-location and retention rules, and agree the proposed schedule.
2. Run the first manual hosted workflow with `publish` false. Review scientific and geometry warnings, and confirm memory and time fit.
3. Demonstrate a builder failure, stage-specific alert and corrected rerun.
4. Verify an [upload-only release](daily-terminations-runbook.md#staging-release-only).
   Latest selection is separate from website approval.
5. Review [website selection and rollback](daily-terminations-runbook.md#promote-and-roll-back)
   and complete the [isolated Slack publication rehearsal](staging-termination-publish.md#live-rehearsal-checkpoints-pending)
   before production cutover.
6. Enable the daily flag only after acceptance and observe successful scheduled runs.

An upload/pointer timeout is uncertain. Inspect saved records and current objects
before retrying; never reuse the same immutable release ID or blindly replay a
pointer write. No cleanup deletes releases automatically.
