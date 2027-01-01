# Daily termination runbook

The workflow is `.github/workflows/daily-terminations.yml`. It runs on a
GitHub-hosted `ubuntu-latest` runner. No self-hosted runner is registered or
required. Complete the [GitHub configuration cutover](#who-sets-the-github-configuration)
before merging the workflow changes. These instructions cover the default
`daily` target. For `target=staging`, follow the [staging candidate runbook](staging-candidate.md)
instead: `publish=false` does not prevent a staging upload.

Cloudflare Cron Triggers and manual operators use the same `workflow_dispatch`
on upstream `main`. GitHub has no native schedule. Daily runs require
`SCIMAP_RUNTIME_READY=true` and default to `publish=false`.

For a production candidate, send `target=daily`, `publish=true`,
`historical=false` and `as_of` set to the current UTC date (`YYYY-MM-DD`;
blank uses the runner's UTC date). Omit `maps_sha` and `website_sha`.
This compares against live data, advances `latest-validated` and, with review
cards enabled, requests one review for all three reviewers. Website selection
requires separate Publish after approval.

Before enabling Cloudflare, confirm this dispatch-only workflow is on `main`
and check for queued, running or completed candidates for the UTC day.
Pause automation at Cloudflare, not via the retired `SCIMAP_DAILY_ENABLED`
variable. Before a manual retry inspect Actions, `latest-validated` and the
review status: a run can fail after publication, and concurrency does not
prevent a second candidate for the same day.

The workflow installs the pinned toolchain on the runner and caches it: R
4.6.1 from `r-version.txt`, every package in `r-packages.lock.csv`, Python
3.12, pandas 2.2.3, geopandas 1.1.0, Tippecanoe 2.79.0, and AWS CLI 2.40.0.
The runtime check requires AWS CLI v2 with `put-object --if-none-match` and
`list-objects-v2 --no-paginate`. Memory and time for a full scientific run on the hosted runner were
not measured. The first manual run below is how the team confirms they fit.

## Release tooling pins

Use the `clvcooke/scimap` checkout `ref` in the `candidate` job of the
[daily workflow](../.github/workflows/daily-terminations.yml) for daily release tooling. The
builder emits a public projection instead of the raw run report. The daily workflow
passes that report to the publisher with `--scientific-report`.

The production review card requires a
[verified grant comparison](daily-termination-operations.md#grant-comparison-for-release-review-s01-57-t06-t08-t10).
The card links to the candidate map and `https://scienceimpacts.org/review/<release-id>`.

Production and [staging](staging-candidate.md#automatic-handoff) derive both
links from the same manifest fields. Only the hosts differ. Neither sends a
card unless `review_summary.release_id` matches the candidate or, **only if
`review_summary` is absent**, `grant_diff.candidate_release_id` matches it.
The object used for the comparison link must have schema version 1.

The workflow still uses
committed `data/` as its schema baseline, not a verified prior upstream capture.
Source column changes are therefore reported as `not_compared`.

The daily publisher and production selector read
`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and `R2_ENDPOINT` (which the
orchestrator can derive from `R2_ACCOUNT_ID`). See the
[staging runbook](staging-termination-publish.md#enablement-prerequisites)
for the separate staging R2 configuration. R2 requests use `--region auto`.
The publisher and private receipt writer use the existing AWS CLI-compatible
transport, with a bounded upload pool for the publisher. Selection of
`latest-validated` uses the installed AWS CLI and verifies the pointer in R2
and at the public URL.
The release builder passes arguments to `terminations.py`, so it uses local
mode and never invokes that script's legacy no-argument uploader.

This pin is for the daily release scripts, not the deployed website. Both targets
of the selector workflow use the AWS CLI transport and get their website selector
from the [shared checkout action](../.github/actions/checkout-termination-selector/action.yml).
The Python 3.12 validation job uses that same action for offline selector checks.
Neither workflow deploys website code. Review and test each pin before updating it.

Uploading an immutable release does not itself move either shared pointer.
The daily workflow only moves `latest-validated.json` after a non-historical
publish with a durable `published` receipt. It never writes
`website-release.json`; use the separate manual workflow below.

## Who sets the GitHub configuration

A repository admin sets these on the `scimap-candidates` environment of
`scienceimpacts/SciMap_Maps`, except the repository variables. Do not put
the values in the repository. This change does not set them.

Before merging, set `R2_ENDPOINT` and `SCIMAP_OPERATIONS_URL` in both GitHub
environments and add the separate `R2_RECEIPTS_*` key pair to
`scimap-candidates`. Verify its existing `R2_ACCESS_KEY_ID` and
`R2_SECRET_ACCESS_KEY` remain available: a manual `publish=false` run still
needs them and `R2_ENDPOINT` to fetch the private county input. Copy the
[staging secrets to their new names](staging-termination-publish.md#enablement-prerequisites)
before merge. Keep the old staging secret names and the repository-level
`SCIMAP_OPERATIONS_URL` until the cutover is complete and runs using the old
workflow have drained. Leave `SCIMAP_REVIEW_CARDS_ENABLED` unset or `false`.

| Name | Kind | Who sets it | Purpose |
| --- | --- | --- | --- |
| `R2_ACCESS_KEY_ID` | Environment secret | Repository admin | R2 access key for the county input, private release records, and publication/selection in `scimap-data`. See access requirements below. |
| `R2_SECRET_ACCESS_KEY` | Environment secret | Repository admin | R2 secret key for that same access key. |
| `SCIMAP_ALERT_WEBHOOK_URL` | Environment secret | Repository admin | Slack incoming webhook for `#scimap-alerts`. Required for failure alerts. |
| `R2_RECEIPTS_ACCESS_KEY_ID` / `R2_RECEIPTS_SECRET_ACCESS_KEY` | Environment secrets | Repository admin | Separate selector key pair for reading durable receipts and retaining selection audits in `scimap-private-inputs`. |
| `R2_ENDPOINT` | Environment variable | Repository admin | `https://17067e7373bbfee2043fe5186d66aeb9.r2.cloudflarestorage.com`. The daily job and the production selector refuse any other value before their first R2 request. |
| `SCIMAP_RUNTIME_READY` | Repository variable | Operations owner, after the team accepts GitHub-hosted runs | Must be `true` or every run fails preflight. |
| `SCIMAP_OPERATIONS_URL` | Environment variable | Operations owner | Bare HTTPS origin of the production approval Worker. Shared by the daily review sender and Slack Publish. |
| `SCIMAP_PRODUCTION_REVIEWER_IDS` | Environment secret | Operations owner | Three distinct Slack member IDs in provisioned order, comma-separated without spaces. |
| `SCIMAP_REVIEW_CARDS_ENABLED` | Environment variable | Operations owner, only after review delivery is authorized | Defaults off. Only the exact value `true` enables cards. |
| `SCIMAP_REVIEW_API_TOKEN` | Environment secret | Repository admin | Same value as the Worker’s `REVIEW_API_TOKEN`, not its `PUBLISH_EXECUTOR_TOKEN`. Provision only after the opt-in is live on `main`; the token does not enable cards by itself. |
| `PUBLISH_EXECUTOR_TOKEN` | Environment secret | Repository admin, when Slack Publish is enabled | Same value as the scimap-operations `PUBLISH_EXECUTOR_TOKEN`. Only runs with a `publish_request_id` receive it. Leave unset until then. |

There is no runner registration step. Preflight and the candidate job both use
`ubuntu-latest`. The candidate timeout stays 180 minutes. Workflow permissions
stay `contents: read` and add `actions: write` so the toolchain caches can be
saved. The runtime check requires Python 3.12, pandas 2.2.3, geopandas 1.1.0,
Tippecanoe 2.79.0, AWS CLI v2 with `put-object --if-none-match` and
`list-objects-v2 --no-paginate`.

## Private county input

`home_119_workTR.csv` is fetched at run time from public OSF
`https://osf.io/m5kb6/download`. It must match the lock: SHA-256
`98299795a87f84df5c8d0b2a6adc782527eb211582c7ea8bfbbb669a2c8e839a`, 50,598,712
bytes.

`county_commute_NIH.csv` stays private. The workflow downloads it from R2
bucket `scimap-private-inputs`, object key `inputs/county_commute_NIH.csv`. It
must match SHA-256
`a94bf35dee0c3086cdfcf458ef5775a133d4925826d9e05868d1a41c98386ac5`, 503,609,766
bytes. That bucket must have no public access and no custom domain. It must
not be `scimap-data`. `scimap-data` is served at `https://data.scienceimpacts.org`,
and the county file must not be stored there under any prefix.

The bucket already exists, with no public access and no custom domain. The
approved `county_commute_NIH.csv` is stored at that key. Its SHA-256 and size
match the lock. Unauthenticated reads are rejected: the R2 endpoint returns
HTTP 400 and no bytes, `https://scimap-private-inputs.r2.dev/inputs/county_commute_NIH.csv`
returns HTTP 403, and `https://data.scienceimpacts.org/inputs/county_commute_NIH.csv`
returns HTTP 403. This repository does not create buckets and does not set
GitHub secrets.

The GitHub `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` secrets must be able
to `GetObject` that key. The fetch command maps those secrets onto the AWS CLI,
forces `AWS_REGION=auto`, and ignores `AWS_CONFIG_FILE` and
`AWS_SHARED_CREDENTIALS_FILE`. A real-AWS region or config file makes R2 return
HTTP 400. A missing secret, a missing object, or a checksum mismatch fails the
fetch step before the orchestrator starts. When the Slack webhook is set, the
alert says the NIH and NSF daily run stopped while fetching the files it needs.
`latest-validated` and `website-release` are not changed.

`SCIMAP_INPUT_ROOT` is not a workflow input. The fetch step writes the two
verified files under the runner temp directory, and the orchestrator reads
those paths.

## Manual run

1. Confirm the private bucket and object exist, the environment secrets above are set, and `SCIMAP_RUNTIME_READY=true`. Keep the Cloudflare trigger paused during the drill.
2. Actions → **Daily termination candidate** → **Run workflow** on the reviewed branch. Keep `target=daily` and leave `maps_sha` and `website_sha` blank; either pin skips the daily jobs.
3. `as_of` blank uses the current UTC date. Set `YYYY-MM-DD` to replay a cutoff.
4. Leave `publish` false for the first hosted run. That run still downloads the private county file, so it reads R2. It does not upload a release or move a pointer. Use it to confirm the toolchain, the scientific job, and the 180-minute hosted-runner memory and disk limit. That fit was not measured in this change.
5. Set `publish` true only when an immutable upload is intended. A missing or blank R2 secret fails at the fetch step before capture. The Slack alert directs the SciMap operations owner to the GitHub run. If fetch succeeded, the same credentials are present for publication.
6. Set `historical` true to keep `latest-validated` where it is. `publish` must also be true if the immutable objects should be stored. Historical never selects a pointer.

The daily and production selection workflows share
`termination-release-publication`, so production selection cannot race an
active daily publish. GitHub can replace an older pending run with a newer
one. Dispatch one selection at a time.

## Staging release only

To upload a new immutable release without selecting it, use a manual run with `publish=true` and `historical=true`. The publisher writes under `s3://scimap-data/terminations/releases/<new-release-id>/` and the public URL `https://data.scienceimpacts.org/terminations/releases/<new-release-id>/`. It refuses a non-empty destination. It does not write `latest-validated.json` or `website-release.json`.

Use a new release id on every attempt. The orchestrator generates one. Do not rerun an id that already has objects.

The daily workflow saves `upload-record.json` privately at
`s3://scimap-private-inputs/records/releases/<release-id>/upload-record.json`
for every published release, including historical ones. The receipt must say
`"status": "published"` and `"transport": "aws-cli"`. `selection-record.json`
must be absent on a historical run. To independently verify the upload, fetch
the public manifest and compare its SHA-256 to `manifest_sha256` in the receipt.
The website selection is unchanged.

If `retain-upload-record` fails, the release may already exist publicly. The
daily run fails before moving `latest-validated`. Check private diagnostics and
private `PutObject` access; don't try to overwrite the immutable release.

For an isolated preview instead of a historical upload, see the [daily staging target](staging-candidate.md).

To rehearse Slack approval and website selection for an uploaded release, follow the [isolated staging publication runbook](staging-termination-publish.md).

## Enable daily Slack review cards

1. Have the operations owner confirm the deployed Worker secret
   `ALLOWED_PREVIEW_HOSTS` includes both `terminations-candidate.scimap.pages.dev`
   and `scienceimpacts.org` (comma-separated hostnames, no schemes or paths).
   The first host serves the exact candidate preview; the second serves
   `/review/<release-id>` for the verified grant comparison.
2. In `scimap-candidates` configure the `SCIMAP_OPERATIONS_URL` variable and
   `SCIMAP_REVIEW_API_TOKEN` and `SCIMAP_PRODUCTION_REVIEWER_IDS` secrets.
   Confirm the list matches the production Worker's full required set and that
   the Worker requires all three approvals and a separate publisher.
3. Leave `SCIMAP_REVIEW_CARDS_ENABLED` unset or `false` until authorized, then
   set it to `true`. Disabled cards do not disable alerts. Enabled delivery
   fails on missing configuration, invalid IDs or an unverifiable comparison.

Only a non-historical candidate that passed upload verification, private
receipt retention and `latest-validated` selection triggers a request. The
request includes the candidate cutoff, available NIH/NSF freshness, the optional
[grant change summary](daily-termination-operations.md#grant-comparison-for-release-review-s01-57-t06-t08-t10)
and all three IDs as `reviewerIds`. There is no staging fallback. A network error or `502 slack_post_failed`
retries the same request up to twice; the service deduplicates by release ID and
manifest hash. Never regenerate or edit the request to work around a conflict.

The card is the only review notification. Data-check and map-coverage
warnings remain in the run diagnostics and summary; they do not post separate
Slack alerts. Use the card and comparison page to review the candidate.

When another production release is active, the service suppresses the card.
The run passes, retaining the upload and `latest-validated` update. The report
records `review_request: suppressed`, `review_request_reason: active_release`
and a `suppressed` review stage. No alert or replacement card is sent. The next
scheduled run after resolution can request a fresh card.

If the card cannot be posted, the daily
run fails at `review-request`, sends a short failure alert with the release ID
and GitHub run link, and records the error in private `daily-report.json`.
The candidate upload and `latest-validated` update remain in place. For these
fixed URLs, `invalid_preview_url` or `invalid_comparison_url` indicates the
corresponding hostname is missing from the Worker allowlist. The Worker never
returns 403; `HTTP 403 (Cloudflare Error NNNN)` means Cloudflare refused the
request before it reached the Worker. Enabling cards
does not enable Slack Publish or change the public website selection.

## Promote and roll back

1. In `scienceimpacts/SciMap_Maps`, go to **Actions → Publish or roll back
   website dataset → Run workflow**. GitHub only offers the button once
   `.github/workflows/select-termination-release.yml` is on the default branch.
2. Leave `target` at `production` (`scimap-candidates`) and enter the exact
   `release_id` from the Slack review card or private `daily-report.json`. Leave
   `pointer` at `default` to select `website-release`. Use `latest-validated`
   only to change the daily pointer; it refuses older cutoffs.
3. Enter the actual `approved_by` and `reason` (both required for website
   selection, even for a dry run). The pinned selector includes these values
   in the public pointer, so don't enter credentials or private notes.
4. Leave `dry_run` checked and run it. Check `previous` and `selection` in the
   step log, or review the old and proposed release IDs in `#scimap-alerts`.
   No R2 pointer or record is written on a dry run.
5. To apply, dispatch with the same inputs and uncheck `dry_run`. Wait for
   success before dispatching again. The selector checks the updated contents
   through both the authenticated R2 origin and the public URL. The run posts
   to `#scimap-alerts` and retains `selection-record.json` as an artifact and
   in `scimap-private-inputs/records/selections/<pointer>/<run-id>-<attempt>.json`.
   Rollback is the same button, with the earlier approved release ID.

No artifact is needed for releases with durable receipts. For older releases
only, enter `legacy_run_id` and leave `publish_request_id` empty. Only this
production route gets `actions: read` to download an artifact if the private
receipt is missing. The run must still have its original, unexpired artifact.
The workflow verifies that the receipt is for the exact requested release.
These two legacy receipts were verified in the following runs:

| Release ID | `legacy_run_id` |
| --- | --- |
| `2026-11-24-daily-20261124T162915Z-02777460` | `45436300310` |
| `2026-11-24-daily-20261124T194615Z-59d0ad1c` | `45472389609` |

The `scimap-candidates` selector uses `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY`
for `ListBucket`, `GetObject` and `PutObject` in `scimap-data`, and the separate
`R2_RECEIPTS_*` key pair to read `scimap-private-inputs/records/releases/*` and
write `scimap-private-inputs/records/selections/*`. The workflow falls back to
an authorized legacy artifact only for a missing receipt, not denied access.
The daily job still uses its existing R2 key for the approved county input,
candidate upload, private receipts and diagnostics.

A red run does not imply the old pointer is still live. An `unconfirmed`
record means the pointer write started but verification did not finish. A
`selected` record means the pointer was verified even if a later audit upload
or Slack notification failed. Read the public pointer before retrying.

### Slack Publish requests

For production Slack Publish, the scimap-operations service starts this same
workflow when an authorized publisher clicks **Publish** in Slack after every
required approval. It sets
`target=production`, `release_id`, `pointer=website-release`, `dry_run=false`,
`expected_manifest_sha256` and `publish_request_id`, and nothing else. Leave
the last two empty for manual runs; a run with only one of them is refused
before it reads storage. Manual selection and rollback work as described
above.

With a `publish_request_id`, the run refuses unless it applies
`website-release` with no `approved_by`, `reason` or `legacy_run_id`, and the
durable receipt's `manifest_sha256` equals `expected_manifest_sha256`. A Slack
dry run is refused without contacting the Worker or accessing storage. A
Slack Publish run also refuses to contact either if `R2_ENDPOINT` or either R2
credential pair is missing. The public pointer records `approved_by: SCIMaP Slack approval` and
`reason: scimap-operations publish request <id>`, never Slack user IDs or free
text. After verifying the receipt and public manifest and reading the current
pointer, the selector asks
`<SCIMAP_OPERATIONS_URL>/v1/publish-requests/<id>/execution` for permission
immediately before its first write to `scimap-data`. The service rechecks the
approvals and publisher and grants one run attempt. Without an exact grant,
no history or pointer is written to `scimap-data`. After the selector
finishes or fails, the run reports `selected`,
`failed_before_write` or `unconfirmed` to `/result`, and the service reads
the public pointer itself before it records the request as published. The
run succeeds only if the Worker returns `published`; HTTP 200 by itself is
not confirmation. The token is only sent to that HTTPS origin, never through a redirect or proxy,
and is not printed.

A failed Slack Publish run is never retried by re-running it: the service
grants only one run attempt per request. If the run says the result was not
recorded, or reports `unconfirmed`, read the pointer and, when the run
retained one, `selection-record.json`, then reconcile the request in
scimap-operations before anyone publishes again.

### Manual fallback

If GitHub Actions is unavailable, use the AWS CLI selector from a clean
website checkout at the daily workflow pin above. Coordinate with the
daily/selection workflow operators so no publish or selection runs in parallel.
Retrieve the receipt from private records or an archived artifact. Put AWS CLI
v2 on `PATH` and set `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and
`R2_ENDPOINT` in a private shell. Do not commit those values.

Read the current pointer before changing it. `latest-validated` is the daily pointer. Before [website cutover](daily-termination-operations.md#grant-comparison-for-release-review-s01-57-t06-t08-t10), changing `website-release` does not switch the live `/grants` dataset. A `website-release` write still needs `--approved-by` and `--reason` recording a real approval. The acceptance demonstration uses `latest-validated` only.

```sh
python scripts/select_termination_release.py \
  --upload-record /path/to-A/upload-record.json \
  --pointer latest-validated
```

That dry run prints the prepared selection and does not write. Add `--apply --record /new/selection-A.json` only for the authorized write. The record path must be new. An `unconfirmed` record means the write result is unknown: read the pointer back and do not retry that record.

Website rollback uses the earlier approved upload record and a new record
path; it does not rebuild data:

```sh
python scripts/select_termination_release.py \
  --upload-record /path/to/earlier/upload-record.json \
  --pointer website-release --apply --record /new/rollback.json \
  --approved-by 'Actual approver' --reason 'Reason for rollback'
```

## Failure notification

`--notify` posts to the Slack webhook. The webhook URL is not printed. A failed alert delivery is a stderr line `Slack alert not delivered: ...` and does not hide the run result.

The public Actions artifact `termination-<run-id>-<attempt>` contains only
`scientific-run.json`, the allowlisted projection, when a release was built.
It is not the full report. GitHub's public job log shows resource usage, not
raw candidate or input-fetch output.

On success or failure, the retention step stores available reports, receipts
and stage logs byte-for-byte in this private archive:

```text
s3://scimap-private-inputs/records/diagnostics/<owner>/<repo>/<run-id>-<attempt>.tar.gz
```

Use the run ID and **attempt** from Actions. As an authorized operator, use
approved read-only R2 credentials (not the workflow's publisher key) and the
R2 S3 endpoint to download the exact key into a private directory:

```sh
aws s3api get-object --endpoint-url "$R2_ENDPOINT" --region auto \
  --bucket scimap-private-inputs \
  --key "records/diagnostics/scienceimpacts/SciMap_Maps/$RUN_ID-$RUN_ATTEMPT.tar.gz" \
  diagnostics.tar.gz
```

The archive contains `daily-report.json`, `analysis/run-report.json`, stage
logs under `stages/`, and any upload or selection receipts that were created.
An early input failure may have only `inputs.log`. Match a successful
release's public `report_sha256` to SHA-256 of `analysis/run-report.json`.
A scientific schema failure leaves both pointers unchanged; its private logs
and scientific report identify the failed checks, when available.

Before relying on hosted retention, the records owner must confirm the bucket
is not publicly routed, the runner can conditionally write to the diagnostics
prefix, authorized operators have read access, and anonymous/unapproved users
do not. Local synthetic tests do not confirm live team access or retention
policy. Agree retention with the records owner. No public fallback is used.
A retention error fails the job and does not undo any completed publish or
pointer write; confirm the actual outcome before retrying. A lost runner or
setup failure before input fetch cannot guarantee an archive.

## Replay a past week

Manual **Run workflow** with `as_of` set to that week's ISO cutoff and `historical` true. Leave `publish` false to rebuild on the runner without uploading. Set `publish` true to store a new immutable release id without moving `latest-validated`. The workflow captures current Grant Witness inputs and applies the cutoff. It does not reuse an old snapshot.

For a frozen snapshot, run locally instead of the workflow:

```sh
python scripts/run_daily_terminations.py \
  --as-of YYYY-MM-DD --historical \
  --source-snapshot /approved/snapshot \
  --scimap /path/to/scimap-at-daily-workflow-pin \
  --source-baseline data --reference-output output \
  --county-commute /approved/county_commute_NIH.csv \
  --district-commute /approved/home_119_workTR.csv \
  --output /new/replay-directory
```

Add `--publish` only when R2 credentials are intentionally present and a new release id should be uploaded. Add `--notify` only when the Slack webhook should receive failure alerts and, without `--publish`, the test-build notice; a successful publish posts nothing to the webhook. Repeat with a new output directory.

## Acceptance checklist

The private bucket and the approved county object are already in place. Before
the live daily workflow drill, confirm the private diagnostics access above,
the existing `scimap-candidates` secrets and `SCIMAP_RUNTIME_READY=true`, and
agree a staging window. The requesting captain is the sole test approver for
that drill; production approvers are unchanged. This follow-up did
not run the live checks.

Dry-run now, from this repository, with Ruby (including its YAML standard
library) on `PATH` for the workflow checks:

```sh
python scripts/daily_termination_acceptance.py --dry-run --evidence /tmp/daily-acceptance.json
```

That command does not contact R2. It checks the workflow pin and gates, runs the missing-secret and schema-failure simulations, and records the local AWS CLI. Evidence for this change is kept outside the repository.

Live steps, in order, when the window is open:

1. Manual run with `publish=false` and the secrets present. This is the memory and time check. Confirm the scientific report passed, no upload or selection record exists, and the job finishes inside 180 minutes without running out of disk or memory.
2. Follow [Staging release only](#staging-release-only) with a fresh cutoff. Verify the upload receipt, absence of a selection record, and unchanged shared pointers.
3. Forced schema failure: copy an approved snapshot, delete the `spent_at_disruption` column from `nih_v3_terminations.csv`, and run with `--source-snapshot` pointing at that copy, `--publish`, and `--notify`. The run must fail at `science`, alert as above, and leave both pointers unchanged. Do not repair the snapshot in place. Use a new output directory for the corrected rerun.
4. For the daily workflow drill, do A-B-A on `latest-validated` only, using releases with the same cutoff or applying the manual checks in an isolated staging deployment. Save A, apply B and check its public `release_id`, then apply A and check it again. The selector refuses older cutoffs; do not work around the guard. `website-release.json` stays unchanged for this daily drill. Test the new website button separately, before the frontend switches to the live pointer, or in a team-approved window.
5. Obtain team sign-off before enabling the Cloudflare trigger.
