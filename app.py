import argparse
import json
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

SEATS = [f'{row}{n}' for row in 'ABCD' for n in range(1, 7)]


class VenueServer(ThreadingHTTPServer):
    request_queue_size = 32


def make_server(db, port=0, ttl=30, clock=time.time):
    def connect():
        con = sqlite3.connect(db, timeout=5)
        con.row_factory = sqlite3.Row
        return con

    with closing(connect()) as con:
        # Additive migration: databases made by the original demo still work.
        con.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS holds(seat TEXT PRIMARY KEY, token TEXT UNIQUE, expiry REAL, booked INTEGER);
        CREATE TABLE IF NOT EXISTS requests(key TEXT PRIMARY KEY, seat TEXT, code INTEGER, body TEXT);
        CREATE TABLE IF NOT EXISTS cancellations(token TEXT PRIMARY KEY, seat TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS audit(
            id INTEGER PRIMARY KEY, seat TEXT NOT NULL, event TEXT NOT NULL,
            detail TEXT NOT NULL, occurred_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS audit_time ON audit(occurred_at DESC, id DESC);
        ''')
    html = Path(__file__).with_name('index.html').read_bytes()

    def log(con, seat, event, detail, now):
        con.execute(
            'INSERT INTO audit(seat, event, detail, occurred_at) VALUES (?, ?, ?, ?)',
            (seat, event, detail, now),
        )

    def sweep(con, now):
        stale = con.execute(
            'SELECT seat, token, expiry FROM holds WHERE booked=0 AND expiry<=?', (now,)
        ).fetchall()
        for row in stale:
            log(con, row['seat'], 'expired', 'Hold timeout', row['expiry'])
            con.execute('DELETE FROM holds WHERE token=?', (row['token'],))

    def snapshot():
        # Read both views inside one SQLite snapshot, without grabbing the writer lock.
        with closing(connect()) as con:
            con.execute('BEGIN')
            now = clock()
            rows = {r['seat']: r for r in con.execute('SELECT * FROM holds')}
            events = [dict(r) for r in con.execute('''
                SELECT id, seat, event, detail, occurred_at FROM audit
                UNION ALL
                SELECT 0, seat, 'expired', 'Hold timeout', expiry
                FROM holds WHERE booked=0 AND expiry<=?
                ORDER BY occurred_at DESC, id DESC LIMIT 50
            ''', (now,))]
        stats = dict(open=0, held=0, booked=0)
        seats = []
        for name in SEATS:
            row = rows.get(name)
            state = (
                'booked' if row and row['booked']
                else 'held' if row and row['expiry'] > now
                else 'open'
            )
            stats[state] += 1
            seats.append(dict(seat=name, state=state, expires_at=row['expiry'] if state == 'held' else None))
        return dict(seats=seats, events=events, counts=stats, server_time=now, ttl=ttl)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, code, body, kind='application/json'):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', kind + '; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == '/':
                return self.reply(200, html, 'text/html')
            if self.path == '/api/venue':
                return self.reply(200, snapshot())
            if self.path == '/api/seats':
                seats = [dict(seat=s['seat'], state=s['state']) for s in snapshot()['seats']]
                return self.reply(200, {'seats': seats})
            self.reply(404, {'error': 'Not found'})

        def do_POST(self):
            operations = {
                '/api/hold': self.hold, '/api/confirm': self.confirm, '/api/cancel': self.cancel,
            }
            if self.path not in operations:
                return self.reply(404, {'error': 'Not found'})
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 4096 or self.headers.get_content_type() != 'application/json':
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeError):
                return self.reply(400, {'error': 'Send a JSON object up to 4 KB'})
            try:
                with closing(connect()) as con, con:
                    con.execute('BEGIN IMMEDIATE')
                    now = clock()
                    sweep(con, now)
                    result = operations[self.path](con, body, now)
            except sqlite3.OperationalError:
                result = (503, {'error': 'Database busy; retry the same action'})
            self.reply(*result)

        def hold(self, con, body, now):
            seat, key = body.get('seat'), self.headers.get('Idempotency-Key', '')
            if seat not in SEATS or not 8 <= len(key) <= 120:
                return 400, {'error': 'Valid seat and request key required'}
            prior = con.execute('SELECT * FROM requests WHERE key=?', (key,)).fetchone()
            if prior:
                if prior['seat'] != seat:
                    log(con, seat, 'declined', 'Request key belongs to another seat', now)
                    return 409, {'error': 'Key belongs to another seat'}
                log(con, seat, 'replayed', f"Original HTTP {prior['code']} returned", now)
                return prior['code'], json.loads(prior['body'])
            current = con.execute('SELECT * FROM holds WHERE seat=?', (seat,)).fetchone()
            if current:
                code, result = 409, {'error': f'{seat} is already held or booked'}
                log(con, seat, 'declined', 'Already booked' if current['booked'] else 'Another active hold', now)
            else:
                token, expiry = uuid4().hex, now + ttl
                con.execute('INSERT INTO holds VALUES (?,?,?,0)', (seat, token, expiry))
                code, result = 201, {'seat': seat, 'token': token, 'expires_at': expiry}
                log(con, seat, 'held', f'{ttl}s temporary hold', now)
            con.execute('INSERT INTO requests VALUES (?,?,?,?)', (key, seat, code, json.dumps(result)))
            return code, result

        def confirm(self, con, body, now):
            token = body.get('token')
            if not isinstance(token, str) or len(token) != 32:
                return 400, {'error': 'Hold token required'}
            row = con.execute('SELECT * FROM holds WHERE token=?', (token,)).fetchone()
            if not row:
                return 409, {'error': 'Hold expired or was released'}
            if row['booked']:
                log(con, row['seat'], 'replayed', 'Original booking returned', now)
            else:
                con.execute('UPDATE holds SET booked=1 WHERE token=?', (token,))
                log(con, row['seat'], 'booked', 'Booking confirmed', now)
            return 200, {'seat': row['seat'], 'state': 'booked'}

        def cancel(self, con, body, now):
            token = body.get('token')
            if not isinstance(token, str) or len(token) != 32:
                return 400, {'error': 'Hold token required'}
            prior = con.execute('SELECT seat FROM cancellations WHERE token=?', (token,)).fetchone()
            if prior:
                log(con, prior['seat'], 'replayed', 'Original cancellation returned', now)
                return 200, {'seat': prior['seat'], 'state': 'canceled'}
            row = con.execute('SELECT * FROM holds WHERE token=?', (token,)).fetchone()
            if not row:
                return 409, {'error': 'No active hold to release'}
            if row['booked']:
                return 409, {'error': 'A confirmed booking cannot be released as a hold'}
            con.execute('DELETE FROM holds WHERE token=?', (token,))
            con.execute('INSERT INTO cancellations VALUES (?,?)', (token, row['seat']))
            log(con, row['seat'], 'canceled', 'Hold released; seat is open', now)
            return 200, {'seat': row['seat'], 'state': 'canceled'}

    return VenueServer(('127.0.0.1', port), Handler)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description='Local transactional ticketing demo')
    p.add_argument('--port', type=int, default=8101)
    p.add_argument('--db', default='seatledger.sqlite3')
    p.add_argument('--hold-seconds', type=int, default=30, choices=range(1, 901), metavar='1..900')
    args = p.parse_args()
    with make_server(args.db, args.port, args.hold_seconds) as s:
        print(f'SeatLedger: http://127.0.0.1:{s.server_port}', flush=True)
        try:
            s.serve_forever()
        except KeyboardInterrupt:
            pass
