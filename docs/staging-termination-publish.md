# Staging Slack publication (T27 / S03.3–S03.4)

Staging uses the [shared release selector](daily-terminations-runbook.md#release-tooling-pins) with a separate protected GitHub environment, credentials, storage, and public pointer. The selector does not send review cards. For preview links and the staging review request, see the [daily staging target](staging-candidate.md).

## Enablement prerequisites

Before merging the workflow cutover, set both environment variables below and
copy the staging secrets to the new names in `scimap-staging-publish`:

| Old secret | New secret |
| --- | --- |
| `R2_STAGING_ACCESS_KEY_ID` | `R2_ACCESS_KEY_ID` |
| `R2_STAGING_SECRET_ACCESS_KEY` | `R2_SECRET_ACCESS_KEY` |
| `R2_STAGING_RECEIPTS_ACCESS_KEY_ID` | `R2_RECEIPTS_ACCESS_KEY_ID` |
| `R2_STAGING_RECEIPTS_SECRET_ACCESS_KEY` | `R2_RECEIPTS_SECRET_ACCESS_KEY` |
| `STAGING_PUBLISH_EXECUTOR_TOKEN` | `PUBLISH_EXECUTOR_TOKEN` |

Retain the old names and the repository-level `SCIMAP_OPERATIONS_URL` until
cutover is complete and all runs using the old workflow have drained. Follow
the [production cutover prerequisites](daily-terminations-runbook.md#who-sets-the-github-configuration)
for `scimap-candidates`; leave daily review cards off.

- In `scienceimpacts/SciMap_Maps`, protect the `scimap-staging-publish` GitHub environment and restrict it to `main`. Set its `PUBLISH_EXECUTOR_TOKEN` secret to the staging approval Worker's executor token, distinct from production. Set the environment variable `SCIMAP_OPERATIONS_URL` to `https://scimap-release-approval-staging.scimap.workers.dev`; the selector rejects a different origin.
- Store all four staging R2 credentials only as secrets of `scimap-staging-publish`, never as repository or organization secrets. Scope `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` to `ListBucket`, `GetObject`, and `PutObject` in `scimap-staging-selection` only. Scope `R2_RECEIPTS_ACCESS_KEY_ID` / `R2_RECEIPTS_SECRET_ACCESS_KEY` to bucket-scoped object read/write on `scimap-staging-receipts`. Set the environment variable `R2_ENDPOINT` to `https://06044e3b62abc41231b5a29a84ac7061.r2.cloudflarestorage.com`; the selector rejects a different endpoint. Keep the receipt bucket private. The daily staging target creates and verifies `records/releases/<release-id>/upload-record.json` automatically after public upload. Do not copy production receipts. Do not grant staging access to `scimap-private-inputs`, copy diagnostics, or reuse production keys. The only input there is `inputs/county_commute_NIH.csv`, for the [daily staging target](staging-candidate.md). Selection history and final records stay in `scimap-staging-receipts`, not in GitHub logs or artifacts.
- Serve `https://pub-cab794f486094a0ab3ede3e7ceb28ab4.r2.dev/terminations/staging-release.json` from `scimap-staging-selection`. `r2.dev` publishes every object key in the selection bucket, so keep only `terminations/staging-release.json` and validated releases under `releases/` there. Only the [daily staging target](staging-candidate.md) writes releases. Leave `r2.dev` disabled on `scimap-staging-receipts`. Preserve `Cache-Control: no-cache`. Save the existing public staging bucket CORS rule before allowing read-only access from `*` so build-specific Pages origins can fetch releases. Verify a browser read from the exact preview origin. Do not change upload permissions, private storage or production CORS. Configure the staging approval Worker to use this same URL for independent confirmation; the Worker and selector read it without redirects, with cache bypass. The selector sends `User-Agent: scimap-release-selector` on public pointer readback because the staging endpoint can reject urllib’s default User-Agent with HTTP 403.
- Host the default staging preview at `https://terminations-staging.scimap.pages.dev/grants`: build an isolated `terminations-staging` Pages branch deployment with `VITE_TERMINATION_SELECTION_URL` set to the public staging pointer URL above. The default selection loader must accept staging manifest URLs on that preview only; setting the pointer alone is not sufficient if the loader still requires production manifests. Limit it to that staging build, **not** the shared Pages preview environment. This hostname/config is a deployment follow-up, not a verified link. Verify a fresh load with no `?release=` reflects the staging pointer before advertising it. Slack's pre-approval link is separate: use a working explicit preview of the immutable release under review.
- Use a dedicated staging Slack callback and accounts/policy for the rehearsal. Keep Approve and Publish separate. Do not retarget a shared Slack app or activate the production Publish adapter.

## Dispatch and verification

The staging relay dispatches `select-termination-release.yml` on upstream `main` with `target=staging`, `release_id`, `expected_manifest_sha256`, `publish_request_id`, and `dry_run=false`. Set `target` explicitly: the workflow defaults to production. Leave `pointer` at the literal `default` and leave `legacy_run_id`, `approved_by`, and `reason` empty. The staging selector does not read or write `website-release` or `latest-validated`. For read-only checks of shared pointers, see [Verify a staging candidate](staging-candidate.md). Send the exact request ID and the 64-character lowercase hexadecimal manifest digest without padding either value with whitespace.

Preflight refusals for invalid dispatch inputs, an invalid GitHub run identity, or a missing or invalid `PUBLISH_EXECUTOR_TOKEN` or `SCIMAP_OPERATIONS_URL` do not contact the Worker or storage. A missing or mismatched `R2_ENDPOINT`, a missing key in either R2 credential pair, or leaving `dry_run` at its default `true` also stops at preflight. Correct the input or setting named in the diagnostic; no grant was claimed and there is no result to reconcile for that run.

A GitHub `Actions: write` token is repository-wide, not workflow-scoped. Keep it in the separately administered relay, which authenticates the staging Worker, validates the request fields, and fixes the repository, workflow, ref and target. Direct dispatch is not an isolation boundary. The selector reads the inputs from GitHub's event payload without echoing them in the job. GitHub still receives that payload; this does not hide it from platform-level event or API access. Confirm who can see the dispatch metadata before using real rehearsal inputs, and do not proceed if that visibility violates the staging privacy policy.

Run the rehearsal attended, with only one request in flight. Wait for the prior Actions run to finish and verify its result against the staging Worker and pointer before requesting another Publish. GitHub concurrency can replace a pending job before it claims or reports a result, even when it does not cancel an active job. Do not use pending runs as a queue or retry a missing or ambiguous result until it is reconciled.

The [offline selector checks](daily-terminations-runbook.md#release-tooling-pins) exercise staging A → B → A, refused claims and uncertain writes without credentials or live dispatch.

The selector claims the approval lease before reading the private receipt or the staging pointer. Without an exact grant it reads no private storage and writes nothing. After the grant, it verifies that the private receipt and public manifest match the approved `staging-<run_id>-1` ID and manifest hash. Both the selector and staging Worker must use `https://pub-cab794f486094a0ab3ede3e7ceb28ab4.r2.dev/releases/<release-id>/manifest.json`. There is no production manifest or legacy artifact fallback. The pinned selector archives the prior staging pointer before writing the new one, then checks the complete pointer at both authenticated R2 and the public staging endpoint. Both reads must equal the selection just written, including that release ID and manifest hash. A failed fetch or mismatch, including the right release ID with an outdated request reason, reports `unconfirmed`. The job distinguishes an authenticated R2 mismatch, a public pointer mismatch, and a public fetch failure without printing pointer data. It does not retry the pointer write.

Result reporting identifies the exact run and attempt. A `selected` report means the selector verified the write; the Worker must independently verify the release ID, hash, public manifest URL and request-specific reason before marking it `published`. An audit upload failure can make the run fail after a verified write. When a local audit is truncated, the selector still attempts to retain the raw record and reports `unconfirmed`. If the result is `unconfirmed` or the Worker does not confirm it, reconcile the request with the Worker and both pointer views before publishing again. Consult the private audit only if it was retained. A refused claim stores no audit.

## Live rehearsal checkpoints (pending)

- [ ] Verify the staging environment, secrets, R2 buckets, and Worker pointer URL against the [enablement prerequisites](#enablement-prerequisites).
- [ ] Deploy and verify both the explicit review preview and the isolated default staging preview.
- [ ] Wire the dedicated Slack callback and staging-only dispatch relay without changing the shared review sender or either shared pointer.
- [ ] Run a real review: capture the persisted Slack approval, check that the pointer did not move, and have a separately authorized publisher request Publish. Verify rejection and stale reviews cannot publish.
- [ ] Rehearse A → B → A with fresh requests. Capture the run/attempt, authorized private record in `scimap-staging-receipts` at `records/selections/staging-release/<run-id>-<attempt>.json`, pointer, manifest byte hash, and a fresh load of the rendered default preview. Confirm the selection bucket contains only `terminations/staging-release.json` and `releases/`, and both shared pointers were unchanged. This does not establish production approval quorum.
