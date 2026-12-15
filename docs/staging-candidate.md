# Daily staging target (S03.4 / T27)

**Not ready for live dispatch.** `daily-terminations.yml` has one manual
`target: staging` path on upstream `main`. It is not a historical publish,
selector or alternate production run. Scheduled runs and the default `daily`
target keep the existing publication path. Do not use a local sender, a
previous release or a parked validation checkout as a substitute.

## Missing prerequisites

- Both clean, reviewed commits must be published through normal validation.
  An unpublished Maps head is not supported. Neither a branch name nor a
  merge ref identifies the approved pair.
- Both scientific notebooks need the exact county allocation file. There is
  **no approved public source** for `county_commute_NIH.csv`. The hosted
  runner therefore stops before candidate checkout. The public OSF district
  file is not interchangeable. Do not copy or expose the private daily file.
  A reviewed public input step would need to supply the locked county file
  under `$RUNNER_TEMP/public-inputs` before `--staging-inputs`.
- The exact pair must produce a validated manifest containing the public
  `grant_diff` against the actual live selection. A totals-only `review_summary`
  is insufficient. The runner's local build cannot publish itself. No isolated
  release writer or staged preview deployment is wired here. A trusted staging
  publisher must independently validate the fresh output and make those exact
  bytes available to the existing immutable release reader before review.
  The selection and receipt buckets are not release stores. Do not grant the
  build shared R2 credentials or use `--historical` to work around this.
- The staging Worker owner must verify routing exclusively to
  `#scimap-alerts-staging`, the immutable Pages host allowlist and no production
  relay. A Worker URL alone does not establish its Slack destination. The site
  owner must verify both rendered pages on the exact deployment, including
  Current/Cumulative counts and dollars and additions/deletions/modifications
  by ID with before/after detail. A 200 app shell is not rendering evidence.

## Protected handoff

Use the main-restricted `scimap-staging-publish` environment, independent
approval and no repository or organization fallbacks. The full lowercase
`maps_sha` and `website_sha` inputs must equal `SCIMAP_STAGING_MAPS_SHA` and
`SCIMAP_STAGING_WEBSITE_SHA` respectively. Leave `as_of` blank, `publish` and
`historical` false. The build receives no secrets, uses the existing daily
runner with enforced validation and local output, and emits the manifest
SHA-256. The release and one-day Actions artifact share the ID
`staging-<run_id>-<run_attempt>`. Reruns are refused.

Before dispatch, independently review both pins and configure the protected
`SCIMAP_STAGING_PUBLIC_RELEASE_PATHS` variable as a JSON array of the exact
public artifact paths relative to the release directory. Include the public
projection `inputs/scientific-run.json`, not `manifest.json` (checked separately).
Never derive this list from a candidate or include raw inputs, private reports,
logs, secrets or code. An absent or mismatched inventory blocks transfer.
Trusted main checks the inventory, validation statuses, revisions, run ID and
file digests before upload and again on the fresh runner. Only checked files
move to `$RUNNER_TEMP/staging-<run_id>-<run_attempt>/public`. This is the
handoff for the still-missing isolated publisher, not publication evidence.
The independent receipt and public readback must match the original digest.

Before review, an independent owner must approve the exact UTF-8 bytes of
`SCIMAP_STAGING_REVIEW_RECEIPT` (environment secret) with their SHA-256 in
`SCIMAP_STAGING_APPROVED_SHA256` (environment variable). No receipt, token,
channel, target host or pointer is a dispatch argument. See the synthetic
fixture in `scripts/test_verify_staging_candidate.py` for field types:

- `main_sha`: trusted workflow SHA. `scienceimpacts/SciMap_Maps` and
  `clvcooke/scimap`: exact published build SHAs.
- `site_sha256`, `production_sha256`, `latest_sha256`: raw response digests
  of the site's `/termination-selection.json`, data origin's
  `website-release.json` and `latest-validated.json`. `live_url` is the
  verified deployed selection URL, either `https://scienceimpacts.org/termination-selection.json`
  or `https://data.scienceimpacts.org/terminations/website-release.json`.
  Never infer it from recency. All three are rechecked after both previews.
- `baseline`, `candidate`: each has `release_id`, `manifest_sha256`,
  `nih_sha256` and `nsf_sha256` (cleaned CSV digests from the manifest-pinned
  scientific report). Only the baseline may use the legacy report path.
- `diff_sha256`: SHA-256 of `json.dumps(manifest['grant_diff'], sort_keys=True,
  separators=(',', ':'), allow_nan=False).encode()` using Python defaults.
- `deployment`: eight lowercase hex digits in `<deployment>.scimap.pages.dev`.
  `grants_sha256`, `review_sha256`: response digests of
  `/grants?release=<candidate>` and `/review/<candidate>` on this deployment.
  `preview_verified` and `staging_route_verified` must both be true, attesting
  the independent checks above. `expires`: Unix seconds, at most 24 hours out.
- `channel`: `#scimap-alerts-staging`; `operations`:
  `https://scimap-release-approval-staging.scimap.workers.dev`.

Only with `SCIMAP_STAGING_REVIEW_CARDS_ENABLED=true` and the staging-only
`SCIMAP_STAGING_REVIEW_API_TOKEN` does the trusted job make one review request
using the verified URLs. A reused review, uncertain response or rerun is not
success. Inspect the Worker and Slack before another attempt. Verify both
links from the actual posted card separately; do not approve or publish.
Neither test fixtures nor this workflow's checks establish live acceptance.
