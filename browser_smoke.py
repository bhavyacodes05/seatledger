"""Optional Chromium acceptance test; the application itself needs only Python."""
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

project = Path(__file__).resolve().parent
with TemporaryDirectory() as directory, subprocess.Popen(
    [sys.executable, str(project / 'app.py'), '--db', str(Path(directory) / 'test.sqlite3'),
     '--port', '0', '--hold-seconds', '8'],
    cwd=project,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
) as server:
    try:
        banner = server.stdout.readline()
        if not banner.startswith('SeatLedger: '):
            raise RuntimeError(server.stderr.read() or banner)
        base = banner.partition(': ')[2].strip()
        assert urlparse(base).hostname == '127.0.0.1', base
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
            page = browser.new_page(viewport={'width': 390, 'height': 844})
            spectator = browser.new_page()
            errors = []
            for tab in (page, spectator):
                tab.on('pageerror', lambda error: errors.append(str(error)))
                tab.goto(base)
            log = page.get_by_role('list', name='Request log')
            audit = page.get_by_role('list', name='Venue audit entries')
            page.get_by_role('button', name='Race two buyers').click()
            expect(log).to_contain_text('201')
            expect(log).to_contain_text('409')
            expect(spectator.get_by_role('button', name='A1 held')).to_be_visible()
            page.get_by_role('button', name='Retry same request').click()
            expect(log).to_contain_text('Same hold token')
            page.get_by_role('button', name='Cancel hold').click()
            expect(spectator.get_by_role('button', name='A1 open')).to_be_visible()
            expect(audit).to_contain_text('canceled')

            page.get_by_role('button', name='A2 open').click()
            page.get_by_role('button', name='Race 12 buyers').click()
            expect(page.get_by_text('12 attempts: 1 held, 11 conflicts', exact=False)).to_be_visible()
            page.get_by_role('button', name='Confirm booking').click()
            expect(page.get_by_role('button', name='A2 booked')).to_be_visible()
            expect(spectator.get_by_role('button', name='A2 booked')).to_be_visible()
            page.get_by_label('Only selected seat').check()
            expect(audit).to_contain_text('A2')
            expect(audit).not_to_contain_text('A1')

            page.get_by_role('button', name='A3 open').click()
            page.get_by_role('button', name='Hold seat').click()
            expect(page.get_by_role('button', name='A3 held')).to_be_visible()
            expect(page.get_by_role('button', name='A3 open')).to_be_visible(timeout=11000)
            expect(audit).to_contain_text('expired')
            expect(page.get_by_role('button', name='Confirm booking')).to_be_disabled()

            page.reload()
            expect(page.get_by_role('button', name='A2 booked')).to_be_visible()
            expect(audit).to_contain_text('canceled')
            assert page.evaluate('document.documentElement.scrollWidth === innerWidth')
            assert not errors, errors
            browser.close()
            print('Browser passed: two tabs, two-buyer race, replay, cancel, burst, booking, audit filter, expiry, reload and mobile width')
    finally:
        server.terminate()
        server.wait(timeout=5)
