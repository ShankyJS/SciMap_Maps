# Verify a staging candidate (S03.4 / T27)

`staging-candidate.yml` is a **read-only preflight**, not a build, deployment,
Slack sender, approval to publish, or evidence of a live grant comparison.
It checks an already staged pair against an independently approved receipt.
It is intentionally unusable until the protected receipt, approval and paired
preview exist. Do not use the selector, a historical publish or a local Slack
sender to fill a gap.

## Getting an exact pair into review

1. Use a separate, independently validated prerequisite change for the backend
   comparison implementation. Keep it unconnected to daily execution, workflow
   triggers, publication and selection. Use the normal validation pipeline to
   publish a review branch; leave it unmerged. Do not export, copy or push a
   parked validation head. If validation itself requires live evidence before
   branch publication, that revision has no supported handoff here.
2. Review and approve full published commit IDs in both repositories, not branch
   names or pull request merge refs. Build only through authorized, isolated
   staging tooling using the existing scientific validation and release builder.
   Never execute a candidate with secrets, private inputs or write access.
   A trusted builder must verify output independently, use a staging-only
   immutable destination, and bind the durable receipt to both clean revisions.
   The public candidate must already be readable at the existing immutable
   release URL. **There is no staging-only writer for that shared bucket in
   this workflow.** The daily credential could write shared pointers even with
   `--historical`; never borrow it. If no safe candidate is available, stop.
3. The private operations owner must verify bucket privacy and authorized access
   before any private transfer. Verify the actual deployed site's selection
   source, immutable upload receipt, live and candidate cleaned-file digests,
   private snapshots and diff bytes. Keep rows, tokens and reviewer identities
   out of the receipt and all public manifests, previews, logs and artifacts.
   Use the existing staging Worker for a release-bound authorized review session,
   limited to `#scimap-alerts-staging` with no production relay or publish action.
   This requires private retrieval and routing enforcement in operations; this
   job cannot establish Slack configuration or read private rows.
4. The website owner must tie an immutable eight-hex Pages deployment to the
   same website SHA and confirm the authorized import and rendering on both
   routes: Current/Cumulative counts and dollars, additions, deletions and
   modifications by ID with before/after detail. No candidate JavaScript gets
   restricted data. A shell returning HTTP 200 is not proof. If private access
   or the paired trusted renderer is absent, do not attest readiness.
5. Preserve the reviewed commits for delivery. Record both SHAs, build IDs and
   the preflight digest. Reverify the delivered tree and rerun on any revision
   change (including integration, rebase or squash). A prerequisite run cannot
   satisfy validation of another head. Production activation is separate.

## Protected handoff

Use only the main-restricted `scimap-staging-publish` environment, with required
independent review. Do not define repository or organization fallbacks. The
operator supplies a compact UTF-8 JSON metadata receipt as environment secret
`SCIMAP_STAGING_REVIEW_RECEIPT`. An independent approver verifies the evidence
above and pins the SHA-256 of its exact bytes (no added newline) in environment
variable `SCIMAP_STAGING_APPROVED_SHA256`. Neither value is a dispatch input.
Restrict administration to trusted owners. No storage, Slack, deployment or
operations tokens are passed. Environment setup is an owner prerequisite.

Receipt fields (see synthetic fixture in `scripts/test_verify_staging_candidate.py`):

- `main_sha`: trusted Maps workflow commit. `scienceimpacts/SciMap_Maps` and
  `clvcooke/scimap`: approved 40-character lowercase commit IDs.
- `site_sha256`, `production_sha256`, `latest_sha256`: exact bytes of the public
  site's `/termination-selection.json` and data origin's `website-release.json`
  and `latest-validated.json`. `live_url` is the verified deployed selection URL,
  either `https://scienceimpacts.org/termination-selection.json` or
  `https://data.scienceimpacts.org/terminations/website-release.json`. Never
  infer it from recency or fall back to another pointer. All three are checked
  before and after, with cache-busting GETs.
- `baseline`, `candidate`: each has `release_id`, `manifest_sha256`, `nih_sha256`
  and `nsf_sha256` (cleaned CSV digests from the verified scientific report).
  Use the exact manifest-pinned `inputs/scientific-run.json` or, only for the
  live baseline, the older `inputs/scientific-run-report.json`. Both require
  matching report digests. Never retry a different path or publish a full report.
- `diff_sha256`: verified private diff digest for exactly those two records.
  `private_import_verified` and `preview_verified`: both true, attested by the
  owners above. This gate checks the approved receipt hash, not private bytes.
- `deployment`: eight lowercase hex digits in `<deployment>.scimap.pages.dev`.
  `grants_sha256`, `review_sha256`: public response body digests of
  `/grants?release=<candidate>` and `/review/<candidate>` on that deployment.
- `channel`: `#scimap-alerts-staging`; `operations`:
  `https://scimap-release-approval-staging.scimap.workers.dev`; `expires`:
  integer Unix seconds, at most 24 hours ahead. All SHA-256 values are lowercase hex.

Dispatch **Verify staging candidate** on `main` with `maps_sha` and `website_sha`.
Only trusted workflow code runs. No candidate checkout, remote script execution,
redirects, artifact uploads or writes. A pass prints only the approved digest.
Before posting, operations must independently match that digest and run to the
still-current, unexpired receipt, recheck live selection and authorized preview,
and enforce the staging channel. If anything changed, stop and repeat approval.
Record real staging card and authorized browser evidence separately.
