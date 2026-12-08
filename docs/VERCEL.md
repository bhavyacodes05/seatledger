# SeatLedger on Vercel

The hosted app uses the Vercel **FastAPI** framework and PostgreSQL. It requires no build or output-directory overrides. The local Python CLI remains separate and keeps using SQLite.

## Settings

| Setting | Value |
| --- | --- |
| Framework preset | **FastAPI** |
| Root Directory | Repository root for the standalone repo. Use `seatledger` only if importing a parent monorepo. |
| Build Command / Output Directory | Leave at framework defaults. |
| Python runtime | 3.12 (`.python-version`) |
| Entry point | `index:app` (declared in `pyproject.toml`) |
| `DATABASE_URL` | Connection URI for a dedicated PostgreSQL database. Prefer its pooled endpoint. Use TLS with `sslmode=require`, `verify-ca`, or `verify-full`; do not expose the URL to browser code. |
| `SEATLEDGER_SESSION_SECRET` | Cryptographically random secret of at least 32 bytes for signed venue cookies. Generate one locally with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. |
| `SEATLEDGER_HOLD_SECONDS` | Optional integer from 1 to 900; defaults to 30. |

Set production variables in **Settings → Environment Variables**. If you also enable Preview, use a separate preview database or database branch and a separate secret. Keep both variables out of Git. The DB login needs permission to create tables and an index during first use; it does not need to create databases, manage roles, or install extensions. Tables are prefixed with `seatledger_`. Leave Vercel's automatic system environment variables on so the app can enforce secure cookie and TLS behavior even when HTTPS terminates upstream.

Deploy from the Git dashboard or use Vercel CLI 48.1.8+ in this project directory. The browser is served by the same FastAPI application and has no separate client build. Inventory and audit history do not depend on local function state. No Vercel Postgres product is assumed, and the repository will not create a cloud database or paid resource for you.

## Checks on a deployed environment

1. Open the HTTPS home page. It should show the 24-seat map and the PostgreSQL mode note. If the configuration is missing, the home page and mutation endpoints return HTTP 503; the app never silently creates a local database.
2. Race 12 buyers: expect one HTTP 201 and eleven HTTP 409s. Retry the winning request, confirm, and reload to see that the booking persists.
3. Open an incognito window or an independent browser profile. Its venue starts empty and it cannot use another venue's token. Two ordinary tabs of the same browser profile do share inventory.
4. Before a broadly shared public link, put Vercel Deployment Protection or suitable request rate limits in front of the demo and set a database budget/usage alert. The signed cookie isolates data; it is not account authentication, abuse prevention, or a limit on how many venues a visitor can create.

Venue cookies are secure, HttpOnly, and same-site. Signed venue cookies expire after 24 hours; deleting a cookie or rotating the secret starts a new venue. The demo does not automatically remove old tables' venue rows, idempotency keys, or audit entries; plan retention for a long-lived deployment.

## Automated verification

The normal `python -m unittest -v` checks SQLite without requiring web dependencies. For hosted tests, install the locked project with `uv sync --locked`, then add test-only HTTPX with `uv pip install httpx`. Set `SEATLEDGER_TEST_DATABASE_URL` to a **disposable local or test-only PostgreSQL database**, then run `uv run --no-sync python -m unittest test_hosted -v`. The hosted tests cover unsafe configuration, cookie isolation, rejection of cross-origin writes, a real concurrent race, cancel/confirm races, and persistence across reinitialization.

For a browser regression against a localhost Uvicorn instance connected to the disposable PostgreSQL database, install Uvicorn and Playwright as test tools, set `SEATLEDGER_BROWSER_TEST_URL` to the loopback origin, and run `python hosted_browser_smoke.py`. This test intentionally rejects non-loopback URLs.
