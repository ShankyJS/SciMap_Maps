"""Collect public evidence on a credential-free runner before requesting staging review."""
from decimal import Decimal
from hashlib import sha256
import json
import time
from uuid import uuid4

import verify_staging_candidate as gate
from select_published_termination_release import TARGETS
from termination_reviews import review_links


def digest(data):
    return sha256(data).hexdigest()


def totals_rows(diff, agency):
    def currency(amount):
        return f'${amount:,.0f}' if amount == int(amount) else f'${amount:,.2f}'

    for scope in ('current', 'cumulative'):
        for field, label, fmt in [('grants', 'grants', lambda n: f'{n:,}'), ('dollars', 'funding loss', currency)]:
            before, after = (Decimal(diff['totals'][side][agency][scope][field]) for side in ('before', 'after'))
            delta = after - before
            change = ('+' if delta > 0 else '-' if delta < 0 else '') + fmt(abs(delta))
            yield [f'{scope.title()} {label}', fmt(before), fmt(after), change]


def check_review(page, diff, changes):
    totals = page.locator('section[aria-labelledby="grant-totals-heading"]')
    totals.wait_for()
    gate.require(totals.locator('dd').all_inner_texts() == [diff['baseline_release_id'], diff['candidate_release_id']])
    bodies = totals.locator('tbody')
    gate.require(bodies.count() == 3)
    for index, agency in enumerate(('combined', 'NIH', 'NSF')):
        rows = bodies.nth(index).locator('tr')
        gate.require(rows.first.inner_text() == ('All agencies' if agency == 'combined' else agency))
        gate.require([row.locator('th,td').all_inner_texts() for row in rows.all()[1:]] == list(totals_rows(diff, agency)))

    section = page.locator('section[aria-labelledby="grant-changes-heading"]')
    section.wait_for()
    expected = []
    for kind in ('deletion', 'modification', 'insertion'):
        group = [row for row in changes if row['category'] == kind]
        section.get_by_text(f'{kind.title()}s ({len(group):,})', exact=True).wait_for()
        expected.extend(group)
    if not expected:
        section.get_by_text('No grant changes were found between these releases.', exact=True).wait_for()
    for start in range(0, len(expected), 25):
        if start:
            section.get_by_role('button', name='Next page').click()
        batch = expected[start:start + 25]
        section.get_by_text(f'Showing {start + 1:,}–{start + len(batch):,} of {len(expected):,} changed grants',
                            exact=True).wait_for()
        rows = section.locator('tbody tr:visible')
        gate.require(rows.count() == len(batch))
        for row, grant in zip(rows.all(), batch):
            kind = grant['category']
            gate.require(row.locator('th div').all_inner_texts()[:2] == [kind.title(), f"{grant['agency']} {grant['grant_id']}"])
            details = row.locator('td li:visible').all_inner_texts()
            gate.require(details and all(('Before: ' in item) == (kind != 'insertion') and
                                         ('After: ' in item) == (kind != 'deletion') for item in details))


def render(links, base, manifest, manifest_sha, changes):
    from playwright.sync_api import sync_playwright

    hashes = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel='chrome', chromium_sandbox=True)
        for key, url in links.items():
            page = browser.new_page(service_workers='block')
            with page.expect_response(base + 'manifest.json') as loaded:
                response = page.goto(url, wait_until='domcontentloaded')
            gate.require(response.status == 200 and response.request.redirected_from is None)
            gate.require(loaded.value.status == 200)
            gate.checked(loaded.value.body(), manifest_sha)
            if key == 'previewUrl':
                details = page.locator('aside[aria-label="Termination data release"]')
                details.wait_for()
                gate.require(details.locator('a').first.get_attribute('href') == base + 'manifest.json')
                gate.require(details.locator('time').all_inner_texts() == [manifest['reporting_week'], manifest['as_of']])
                hashes['grants_sha256'] = digest(response.body())
            else:
                check_review(page, manifest['grant_diff'], changes)
                hashes['review_sha256'] = digest(response.body())
            gate.require(page.url == url)
            page.close()
        browser.close()
    return hashes


def evidence(env, revisions, run, fetch):
    deployment = env['STAGING_DEPLOYMENT']
    manifest_sha = env['BUILT_MANIFEST_SHA256']
    manifest, _, report = gate.release(run, manifest_sha, fetch)
    gate.check_code(manifest, revisions)
    links = review_links(manifest, deployment)
    diff = manifest['grant_diff']
    before, prior_sha = diff['baseline_release_id'], diff['baseline_manifest_sha256']
    site = gate.live_selection(fetch, before, prior_sha)
    production, latest = (fetch(f'{url}?verify={uuid4().hex}') for url in (gate.PRODUCTION, gate.LATEST))
    base = f'{gate.STAGING_RELEASES}/{run}/'
    files = {}

    def read(path):
        files[path] = fetch(base + path)
        return files[path]

    prior, _ = gate.comparison(manifest, read, fetch)
    changes = gate.parse(files['tables/grant_changes.json'])
    rendered = render(links, base, manifest, manifest_sha, changes)

    def record(release_id, checksum, science):
        return dict(release_id=release_id, manifest_sha256=checksum, **{
            agency + '_sha256': science['outputs'][agency + '_terminations_clean.csv']['sha256']
            for agency in ('nih', 'nsf')})

    return {
        gate.MAPS: revisions['maps_sha'], gate.WEBSITE: revisions['website_sha'], 'main_sha': env['GITHUB_SHA'],
        'channel': '#scimap-alerts-staging', 'operations': TARGETS['staging'].operations_origin,
        'live_url': gate.SITE, 'site_sha256': digest(site), 'production_sha256': digest(production),
        'latest_sha256': digest(latest), 'deployment': deployment, 'expires': int(time.time()) + 1800,
        'baseline': record(before, prior_sha, prior), 'candidate': record(run, manifest_sha, report),
        'diff_sha256': digest(json.dumps(diff, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()),
        **rendered,
    }
