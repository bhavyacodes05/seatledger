"""Optional Chromium acceptance test; the application itself needs only Python."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from playwright.sync_api import expect, sync_playwright
from app import make_server

with TemporaryDirectory() as directory, make_server(Path(directory)/'test.sqlite3') as server:
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get('CHROMIUM_PATH'))
            page = browser.new_page(viewport={'width':390,'height':844})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(f'http://127.0.0.1:{server.server_port}')
            log = page.get_by_role('list',name='Request log')
            page.get_by_role('button',name='Race two buyers').click()
            expect(log).to_contain_text('201')
            expect(log).to_contain_text('409')
            page.get_by_role('button',name='Retry same request').click()
            expect(log).to_contain_text('Same hold token')
            page.get_by_role('button',name='Confirm booking').click()
            expect(page.get_by_role('button',name='A1 booked')).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth === innerWidth')
            assert not errors, errors
            browser.close()
            print('Browser passed (mobile width): race, retry, confirm')
    finally:
        server.shutdown()
        thread.join()
