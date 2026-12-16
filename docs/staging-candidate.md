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
- The exact pair must build a release whose manifest has `grant_diff` with
  status `compared` against the actual live selection, plus the public files
  `tables/grant_changes.json` (the changed grants) and
  `tables/grant_review.json` (the next baseline). The build passes
  `--compare-live`, so the pinned Maps revision must support it.
  A missing comparison stops the run before upload.
- The website preview must read the candidate from
  `https://pub-cab794f486094a0ab3ede3e7ceb28ab4.r2.dev/releases/<release-id>/`.
  The production site reads only `data.scienceimpacts.org`.
- The website revision must load the manifest-pinned
  `tables/grant_changes.json` for the grant comparison
  (https://github.com/clvcooke/scimap/pull/59).
- `scimap-staging-publish` needs required reviewers. The receipt below names
  the uploaded manifest and its previews, so it can only be written after
  `staging-publish` and before `staging` starts. Without that pause the review
  job fails, and reruns are refused.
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
`historical` false. Reruns are refused. The run has three jobs:

1. `staging-build`: trusted main reads `inputs/county_commute_NIH.csv` from
   `scimap-staging-receipts` with the receipts key and checks its locked
   SHA-256. It installs main's locked tools, so a candidate with different
   locks needs those merged first. The candidate code then runs only inside a
   container with no credentials, trusted files or runner command files, and
   read-only tools. Trusted main checks its output before the one-day artifact
   upload. The release and artifact share the ID
   `staging-<run_id>-<run_attempt>`.
2. `staging-publish`: a fresh runner repeats that check and uploads with the
   selection key to new keys under `releases/<release-id>/` in
   `scimap-staging-selection`, manifest last. Map tiles are verified
   only by R2's Content-MD5 check at upload; every other file is also read back
   from its public URL. It never overwrites an object or writes a pointer.
3. `staging`: verifies the public candidate, both previews and the receipt,
   then requests one review card. It has no storage key.

Before dispatch, independently review both pins and configure the protected
`SCIMAP_STAGING_PUBLIC_RELEASE_PATHS` variable as a JSON array of the exact
public artifact paths relative to the release directory, spelled as in
`manifest.artifacts`. Use the manifest's template for each tile level, such as
`tiles/states/{z}/{x}/{y}.pbf`. Include `inputs/scientific-run.json`,
`tables/grant_changes.json` and `tables/grant_review.json`, not
`manifest.json` (checked separately). Never derive this list from a candidate
or include raw inputs, private reports, logs, secrets or code. An absent or
mismatched inventory blocks transfer. The check covers the inventory,
validation statuses, revisions, run ID, every file or tile-tree digest, the
grant comparison, and that `scientific-run.json` holds only the public
projection fields. The receipt and public readback must match the original
manifest digest.

Set the protected `SCIMAP_STAGING_PUBLIC_TILE_LAYERS` from the independently
reviewed website release definitions, never from candidate tiles. It maps each
tile directory to allowed layer names and their public property types (`string`,
`number`, `boolean`). For example, `{"states":{"states":{"id":"string"}}}`
illustrates the format only. Both handoffs decode each raw or gzip MVT 2
polygon tile against this contract before transfer. Missing definitions block
publication.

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
  fixed site selector `https://scienceimpacts.org/termination-selection.json`.
  Before artifact upload, before staging publication and at review, a fresh
  read must match the baseline release ID, canonical manifest URL and digest.
  Never infer it from recency. All three are rechecked after both previews.
- `baseline`, `candidate`: each has `release_id`, `manifest_sha256`,
  `nih_sha256` and `nsf_sha256` (cleaned CSV digests from the manifest-pinned
  scientific report). Only the baseline may use the legacy report path.
  Without a manifest-pinned `grant_review` table, only the exact
  `2026-10-23-s01-reviewed-20261118-guam-local` release is supported.
  Its manifest and both cleaned-file hashes must match the trusted pins.
  The verifier reads the public rows from Maps commit `1eeb67ef6e34b1f6917de6673c577c25575ebb5c`
  and checks their digest before parsing. Organization totals alone do not establish grant IDs.
- `diff_sha256`: the rows are in `tables/grant_changes.json`, pinned by the
  manifest. This is the SHA-256 of `json.dumps(manifest['grant_diff'], sort_keys=True,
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
