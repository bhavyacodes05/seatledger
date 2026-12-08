"""Verify the hosted browser flow against a localhost ASGI server and test DB only."""
import os
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

base = os.environ['SEATLEDGER_BROWSER_TEST_URL']
parsed = urlsplit(base)
if parsed.hostname != '127.0.0.1' or parsed.scheme not in {'http', 'https'}:
    raise ValueError('Point this mutation smoke test at a localhost copy with a disposable database')

with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
    context = browser.new_context(viewport={'width': 390, 'height': 844}, ignore_https_errors=True)
    other_context = browser.new_context(ignore_https_errors=True)
    page, sibling, outsider = context.new_page(), context.new_page(), other_context.new_page()
    errors = []
    for tab in (page, sibling, outsider):
        tab.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(base)
    expect(page.get_by_text('This browser has its own PostgreSQL venue.', exact=False)).to_be_visible()
    sibling.goto(base)
    outsider.goto(base)
    page.get_by_role('button', name='Race 12 buyers').click()
    expect(page.get_by_text('12 attempts: 1 held, 11 conflicts', exact=False)).to_be_visible(timeout=10000)
    page.get_by_role('button', name='Retry same request').click()
    expect(page.get_by_role('list', name='Request log')).to_contain_text('Same hold token')
    page.get_by_role('button', name='Confirm booking').click()
    expect(page.get_by_role('button', name='A1 booked')).to_be_visible()
    page.reload()
    expect(page.get_by_role('button', name='A1 booked')).to_be_visible()
    sibling.reload()
    expect(sibling.get_by_role('button', name='A1 booked')).to_be_visible()
    expect(outsider.get_by_role('button', name='A1 open')).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth === innerWidth')
    assert not errors, errors
    browser.close()
    print('Hosted browser passed: 12 contenders, retry, persisted booking, shared tabs and isolated browser')
