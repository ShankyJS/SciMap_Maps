# Daily staging target (S03.4 / T27)

Dispatch `daily-terminations.yml` on upstream `main` with `target=staging`, the
full reviewed `maps_sha` and `website_sha`, blank `as_of`, and both `publish`
and `historical` false. This builds and uploads a fresh staging release and
requests one Slack review. It does **not** select a release. Schedules and the
`daily` default use the separate daily path. Staging refuses reruns.

## Configure the environment once

Use `scimap-staging-publish`, restricted to `main` without required GitHub
reviewers, wait timers, or repository/organization credential fallbacks.
Configure [staging storage, executor and relay](staging-termination-publish.md).
Keep the locked county input in `scimap-staging-receipts`. No per-run secret,
receipt copy, digest entry, deployment approval or local sender is needed.

- Set `SCIMAP_STAGING_MAPS_SHA` and `SCIMAP_STAGING_WEBSITE_SHA` to published,
  reviewed, lowercase 40-character SHAs supporting `--compare-live` and the
  manifest-pinned grant comparison. Update main's tool locks first if needed.
- Set `SCIMAP_STAGING_DEPLOYMENT` to the eight lowercase hex digits of the
  immutable `<deployment>.scimap.pages.dev` build of that website SHA. Allow
  that host on the staging Worker and allow browser reads from it on staging
  R2. The site must resolve `staging-<run_id>-1` only on preview hosts, under
  `https://pub-cab794f486094a0ab3ede3e7ceb28ab4.r2.dev/releases/`.
- Verify the staging Worker's Slack installation, default reviewer set,
  `#scimap-alerts-staging` destination, staging-only relay and staging pointer
  readback before enabling sends. `/health` cannot attest to Slack routing.
  Set `SCIMAP_STAGING_CHANNEL_ID` to that channel ID and `SCIMAP_OPERATIONS_URL`
  to `https://scimap-release-approval-staging.scimap.workers.dev`. Both must
  match the trusted pins. Set only the staging `SCIMAP_STAGING_REVIEW_API_TOKEN`
  secret and enable `SCIMAP_STAGING_REVIEW_CARDS_ENABLED=true`. Disable the
  flag to stop requests. Never use production credentials or a production relay.
- Set `SCIMAP_STAGING_PUBLIC_RELEASE_PATHS` to a JSON array of independently
  reviewed paths relative to the release directory as in `manifest.artifacts`.
  Include tile templates such as `tiles/states/{z}/{x}/{y}.pbf`,
  `inputs/scientific-run.json`, `tables/grant_changes.json` and
  `tables/grant_review.json`, not `manifest.json` (checked separately).
  Never derive this list from a candidate or include private data or code.
- Set `SCIMAP_STAGING_PUBLIC_TILE_LAYERS` from the reviewed website definitions,
  not candidate tiles. Map each tile directory to allowed layers and public
  property types (`string`, `number`, `boolean`), for example
  `{"states":{"terminations_states":{"state":"string"}}}` (format only).

## Automatic handoff

1. **staging-build** checks the pins and locked inputs, then runs candidate
   code with main's locked tools in a container without credentials or runner
   command files. The comparison uses the live site selection, not the newest
   release. Trusted main checks the public projection, inventory, digests,
   tile properties, grant rows and totals before a one-day artifact transfer.
2. **staging-publish** repeats validation on a fresh runner, then creates
   `releases/staging-<run_id>-1/` objects in `scimap-staging-selection`,
   manifest last. R2 verifies Content-MD5 on every upload. Public reads verify
   every non-tile file. A separate step uses only the private receipts key to
   create and read back `records/releases/<release-id>/upload-record.json`.
   Neither step writes a pointer or overwrites an existing object.
3. **staging-preview** uses a separate runner without storage or Worker secrets.
   Chrome loads `/grants?release=<release-id>` and `/review/<release-id>` on
   the pinned Pages deployment. Both must load the exact staging manifest.
   The grants view must render the release dates and manifest link. Comparison
   checks cover both IDs, Current and Cumulative counts and funding, change
   categories, grant IDs and before/after detail across all pages. An HTTP 200
   shell is not enough. The job passes short-lived evidence and its digest to
   the same run only. These are integrity checks, not Slack authorization.
4. **staging** independently rechecks published commits, same-run manifest,
   cleaned output hashes, comparison and both preview responses. It checks
   `/termination-selection.json`, `website-release.json` and `latest-validated.json`
   against the evidence before and after verification. The live site ID,
   canonical URL and manifest digest must match the baseline. A baseline
   without `grant_review` must match the exact legacy pins and public rows in
   `scripts/verify_staging_candidate.py`. Only then does it make one staging
   review POST and read back the Slack channel, message and release by identity.

A handoff failure names the check, not the rejected data. For `inventory`,
compare the release with the approved paths. Tile directories must contain
only PBF files; exclude generated `metadata.json` before hashing, never by
expanding the allowlist. For `release-validation`, check the `candidate`
manifest, metric definitions, point policy and tile descriptors against the
website builder. Scientific and release validation must both be `passed`.

For `comparison`, the producer rounds individual review amounts to cents
but sums full-precision organization amounts before rounding. The check
bounds the resulting difference by half a cent per contributing rounded
amount plus final rounding. Unchanged amounts cancel when checking movement
between cutoffs. This bound does not apply to `downloads`: organization
sums must match the reported totals exactly after rounding once.

A failure before POST means no card. A reused review, uncertain POST or failed
readback is not success: inspect the Worker and Slack before another dispatch.
Do not retry blindly. **Approve** and authorized **Publish** on the Slack card
remain separate. Only that Worker and relay handoff can authorize the staging
selector. Check the [cutover runbook](staging-termination-publish.md) for
pointer verification and reconciliation. Offline tests do not establish live
acceptance.
