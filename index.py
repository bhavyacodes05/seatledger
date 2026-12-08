"""Vercel FastAPI entry point: one durable, cookie-isolated demo per browser."""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from functools import lru_cache
from urllib.parse import urlsplit

import psycopg
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from app import HEADERS, INDEX, OPERATIONS
from seatstore import SeatStore

HTML = INDEX.read_text(encoding='utf-8')
MAX_BODY_SIZE = 4096
COOKIE_TTL = 24 * 60 * 60
COOKIE_RE = re.compile(r'([0-9a-f]{1,12})\.([a-f0-9]{32})\.([a-f0-9]{64})', re.ASCII)
logger = logging.getLogger('seatledger')
app = FastAPI(
    title='SeatLedger',
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    redirect_slashes=False,
)


class Unconfigured(Exception):
    pass


def settings():
    dsn = os.getenv('DATABASE_URL', '')
    secret = os.getenv('SEATLEDGER_SESSION_SECRET', '')
    try:
        ttl = int(os.getenv('SEATLEDGER_HOLD_SECONDS', '30'))
        parsed = urlsplit(dsn)
        tls = psycopg.conninfo.conninfo_to_dict(dsn).get('sslmode') if dsn else None
    except (ValueError, psycopg.Error) as exc:
        raise Unconfigured from exc
    if parsed.scheme not in {'postgres', 'postgresql'} or not parsed.hostname:
        raise Unconfigured
    if len(secret.encode()) < 32 or not 1 <= ttl <= 900:
        raise Unconfigured
    if os.getenv('VERCEL') == '1' and tls not in {'require', 'verify-ca', 'verify-full'}:
        raise Unconfigured
    return dsn, secret.encode(), ttl


@lru_cache(maxsize=2)
def postgres(dsn, ttl):
    return SeatStore(dsn, ttl, remote=True)


def signature(payload, secret):
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def make_cookie(secret):
    issued_at = format(int(time.time()), 'x')
    venue = secrets.token_hex(16)
    payload = issued_at + '.' + venue
    return payload + '.' + signature(payload, secret)


def venue_from_cookie(value, secret):
    match = COOKIE_RE.fullmatch(value)
    if not match:
        return None
    issued, venue, given = match.groups()
    if not hmac.compare_digest(given, signature(issued + '.' + venue, secret)):
        return None
    age = int(time.time()) - int(issued, 16)
    return venue if 0 <= age < COOKIE_TTL else None


def cookie_options(request):
    secure = request.url.scheme == 'https' or os.getenv('VERCEL') == '1'
    return ('__Host-seatledger-venue' if secure else 'seatledger-venue'), secure


def no_config():
    return JSONResponse(
        {'error': 'Hosted SeatLedger needs a PostgreSQL database and a session secret.'},
        status_code=503, headers=HEADERS,
    )


def busy():
    return JSONResponse(
        {'error': 'Database unavailable; reload or retry the same action.'},
        status_code=503, headers=HEADERS,
    )


def require_venue(request, secret):
    name, _ = cookie_options(request)
    return venue_from_cookie(request.cookies.get(name, ''), secret)


def same_site(request):
    # JSON requests can't be silently submitted by an external HTML form.
    # There is no cross-origin resource sharing, and the cookie is Strict.
    if request.headers.get('sec-fetch-site') in {'cross-site', 'same-site'}:
        return False
    origin = request.headers.get('origin')
    if not origin:
        return True
    target = urlsplit(str(request.base_url))
    # Vercel terminates HTTPS at its edge before forwarding requests.
    scheme = 'https' if os.getenv('VERCEL') == '1' else target.scheme
    return origin == f'{scheme}://{target.netloc}'


@app.get('/')
def home(request: Request):
    try:
        _, secret, _ = settings()
    except Unconfigured:
        return HTMLResponse(
            '<!doctype html><html lang="en"><meta charset="utf-8"><title>SeatLedger</title>'
            '<h1>SeatLedger</h1><p>This hosted demo has not been connected to its database.</p></html>',
            status_code=503, headers=HEADERS,
        )
    response = HTMLResponse(HTML, headers=HEADERS)
    name, secure = cookie_options(request)
    if not venue_from_cookie(request.cookies.get(name, ''), secret):
        response.set_cookie(
            name, make_cookie(secret), max_age=COOKIE_TTL, httponly=True, secure=secure,
            samesite='strict', path='/',
        )
    return response


@app.get('/api/venue')
@app.get('/api/seats')
def inventory(request: Request):
    try:
        dsn, secret, ttl = settings()
    except Unconfigured:
        return no_config()
    venue = require_venue(request, secret)
    if not venue:
        return JSONResponse({'error': 'Open or reload the demo to start a venue.'}, 401, headers=HEADERS)
    try:
        result = postgres(dsn, ttl).snapshot(venue)
    except psycopg.Error:
        logger.warning('SeatLedger could not read PostgreSQL')
        return busy()
    if request.url.path == '/api/seats':
        result = {'seats': [dict(seat=seat['seat'], state=seat['state']) for seat in result['seats']]}
    return JSONResponse(result, headers=HEADERS)


@app.post('/api/{operation}')
async def action(operation: str, request: Request):
    if operation not in OPERATIONS:
        return JSONResponse({'error': 'Not found'}, 404, headers=HEADERS)
    try:
        dsn, secret, ttl = settings()
    except Unconfigured:
        return no_config()
    if not same_site(request):
        return JSONResponse({'error': 'Cross-origin writes are not allowed.'}, 403, headers=HEADERS)
    venue = require_venue(request, secret)
    if not venue:
        return JSONResponse({'error': 'Open or reload the demo to start a venue.'}, 401, headers=HEADERS)

    try:
        media_type = request.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        if media_type != 'application/json' or int(request.headers.get('content-length', '0')) > MAX_BODY_SIZE:
            raise ValueError
        payload = bytearray()
        async for chunk in request.stream():
            if len(payload) + len(chunk) > MAX_BODY_SIZE:
                raise ValueError
            payload.extend(chunk)
        body = json.loads(payload)
        if not isinstance(body, dict):
            raise ValueError
    except (ValueError, UnicodeError):
        return JSONResponse({'error': 'Send a JSON object up to 4 KB'}, 400, headers=HEADERS)

    try:
        def update():
            return postgres(dsn, ttl).act(operation, body, request.headers.get('idempotency-key', ''), venue)

        code, result = await run_in_threadpool(update)
    except psycopg.Error:
        logger.warning('SeatLedger could not write to PostgreSQL')
        return busy()
    return JSONResponse(result, code, headers=HEADERS)
