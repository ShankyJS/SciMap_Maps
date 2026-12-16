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

## Workflow setup and enablement

This section covers the `daily` target. The [staging target](staging-candidate.md) has separate prerequisites and storage.

The workflow runs on GitHub-hosted `ubuntu-latest`.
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
