"""Storage and transactional business rules shared by the CLI and ASGI app."""
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from uuid import uuid4

SEATS = tuple(f'{row}{n}' for row in 'ABCD' for n in range(1, 7))
LOCAL = 'local'

SCHEMA = '''
CREATE TABLE IF NOT EXISTS seatledger_venue (
    venue TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS seatledger_hold (
    venue TEXT NOT NULL REFERENCES seatledger_venue(venue) ON DELETE CASCADE,
    seat TEXT NOT NULL, token TEXT NOT NULL, expiry DOUBLE PRECISION NOT NULL,
    booked INTEGER NOT NULL CHECK (booked IN (0, 1)),
    PRIMARY KEY (venue, seat), UNIQUE (venue, token)
);
CREATE TABLE IF NOT EXISTS seatledger_request (
    venue TEXT NOT NULL REFERENCES seatledger_venue(venue) ON DELETE CASCADE,
    key TEXT NOT NULL, seat TEXT NOT NULL, code INTEGER NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY (venue, key)
);
CREATE TABLE IF NOT EXISTS seatledger_cancellation (
    venue TEXT NOT NULL REFERENCES seatledger_venue(venue) ON DELETE CASCADE,
    token TEXT NOT NULL, seat TEXT NOT NULL, PRIMARY KEY (venue, token)
);
CREATE TABLE IF NOT EXISTS seatledger_audit (
    id IDENTITY_COLUMN, venue TEXT NOT NULL REFERENCES seatledger_venue(venue) ON DELETE CASCADE,
    seat TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL,
    occurred_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS seatledger_audit_venue_time
    ON seatledger_audit(venue, occurred_at DESC, id DESC);
'''


class SessionSQL:
    def __init__(self, connection, remote):
        self.connection = connection
        self.remote = remote

    def execute(self, sql, args=()):
        if self.remote:
            sql = sql.replace('?', '%s')
        return self.connection.execute(sql, args)


class SeatStore:
    def __init__(self, database, ttl=30, clock=time.time, remote=False):
        self.database, self.ttl, self.clock, self.remote = database, ttl, clock, remote
        if remote:
            import psycopg
            from psycopg.rows import dict_row
            self.driver, self.row_factory = psycopg, dict_row
        else:
            self.driver = sqlite3
        self.initialize()

    def connect(self):
        if self.remote:
            return self.driver.connect(
                self.database, row_factory=self.row_factory, connect_timeout=5,
                prepare_threshold=None,
            )
        con = sqlite3.connect(self.database, timeout=5)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA foreign_keys=ON')
        return con

    @contextmanager
    def connection(self):
        with closing(self.connect()) as con, con:
            yield SessionSQL(con, self.remote)

    def initialize(self):
        if self.remote:
            sql = SCHEMA.replace('IDENTITY_COLUMN', 'BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY')
            with self.connection() as q:
                # Serialize additive schema creation across cold Vercel instances.
                q.execute("SET LOCAL lock_timeout = '5s'")
                q.execute('SELECT pg_advisory_xact_lock(?)', (592_664_101,))
                for statement in sql.split(';'):
                    if statement.strip():
                        q.execute(statement)
        else:
            with closing(self.connect()) as con:
                con.executescript(
                    'PRAGMA journal_mode=WAL;'
                    + SCHEMA.replace('IDENTITY_COLUMN', 'INTEGER PRIMARY KEY')
                )
            self.migrate_local()

    def migrate_local(self):
        # Copy the original single-venue schema only once, leaving old tables intact.
        with self.connection() as q:
            q.execute('BEGIN IMMEDIATE')
            result = q.execute('INSERT INTO seatledger_venue VALUES (?) ON CONFLICT DO NOTHING', (LOCAL,))
            if not result.rowcount:
                return
            tables = {row['name'] for row in q.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for old, new, columns in (
                ('holds', 'seatledger_hold', 'seat, token, expiry, booked'),
                ('requests', 'seatledger_request', 'key, seat, code, body'),
                ('cancellations', 'seatledger_cancellation', 'token, seat'),
                ('audit', 'seatledger_audit', 'seat, event, detail, occurred_at'),
            ):
                if old in tables:
                    order = ' ORDER BY id' if old == 'audit' else ''
                    q.execute(
                        f'INSERT INTO {new}(venue, {columns}) SELECT ?, {columns} FROM {old}{order}',
                        (LOCAL,),
                    )

    def snapshot(self, venue=LOCAL):
        with self.connection() as q:
            if self.remote:
                q.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            else:
                q.execute('BEGIN')
            now = self.clock()
            rows = {r['seat']: r for r in q.execute('SELECT * FROM seatledger_hold WHERE venue=?', (venue,))}
            events = [dict(r) for r in q.execute('''
                SELECT id, seat, event, detail, occurred_at FROM seatledger_audit WHERE venue=?
                UNION ALL
                SELECT 0, seat, 'expired', 'Hold timeout', expiry
                FROM seatledger_hold WHERE venue=? AND booked=0 AND expiry<=?
                ORDER BY occurred_at DESC, id DESC LIMIT 50
            ''', (venue, venue, now))]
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
        return dict(seats=seats, events=events, counts=stats, server_time=now, ttl=self.ttl,
                    storage='postgresql' if self.remote else 'sqlite')

    @staticmethod
    def audit(q, venue, seat, event, detail, now):
        q.execute(
            'INSERT INTO seatledger_audit(venue, seat, event, detail, occurred_at) VALUES (?, ?, ?, ?, ?)',
            (venue, seat, event, detail, now),
        )

    def sweep(self, q, venue, now):
        stale = q.execute(
            'SELECT seat, token, expiry FROM seatledger_hold WHERE venue=? AND booked=0 AND expiry<=?',
            (venue, now),
        ).fetchall()
        for row in stale:
            self.audit(q, venue, row['seat'], 'expired', 'Hold timeout', row['expiry'])
            q.execute('DELETE FROM seatledger_hold WHERE venue=? AND token=?', (venue, row['token']))

    def act(self, operation, body, key='', venue=LOCAL):
        if operation == 'hold':
            seat = body.get('seat')
            if seat not in SEATS or not 8 <= len(key) <= 120:
                return 400, {'error': 'Valid seat and request key required'}
        else:
            token = body.get('token')
            if not isinstance(token, str) or len(token) != 32:
                return 400, {'error': 'Hold token required'}
        action = {'hold': self.hold, 'confirm': self.confirm, 'cancel': self.cancel}[operation]
        with self.connection() as q:
            if self.remote:
                # Constant-scope (one venue) write lock even when the seat row is absent.
                q.execute("SET LOCAL lock_timeout = '5s'")
                q.execute('INSERT INTO seatledger_venue VALUES (?) ON CONFLICT DO NOTHING', (venue,))
                q.execute('SELECT venue FROM seatledger_venue WHERE venue=? FOR UPDATE', (venue,)).fetchone()
            else:
                q.execute('BEGIN IMMEDIATE')
            now = self.clock()
            self.sweep(q, venue, now)
            return action(q, venue, body, key, now)

    def hold(self, q, venue, body, key, now):
        seat = body['seat']
        prior = q.execute(
            'SELECT * FROM seatledger_request WHERE venue=? AND key=?', (venue, key)
        ).fetchone()
        if prior:
            if prior['seat'] != seat:
                self.audit(q, venue, seat, 'declined', 'Request key belongs to another seat', now)
                return 409, {'error': 'Key belongs to another seat'}
            self.audit(q, venue, seat, 'replayed', f"Original HTTP {prior['code']} returned", now)
            return prior['code'], json.loads(prior['body'])
        current = q.execute(
            'SELECT * FROM seatledger_hold WHERE venue=? AND seat=?', (venue, seat)
        ).fetchone()
        if current:
            code, result = 409, {'error': f'{seat} is already held or booked'}
            self.audit(q, venue, seat, 'declined', 'Already booked' if current['booked'] else 'Another active hold', now)
        else:
            token, expiry = uuid4().hex, now + self.ttl
            q.execute('INSERT INTO seatledger_hold VALUES (?, ?, ?, ?, 0)', (venue, seat, token, expiry))
            code, result = 201, {'seat': seat, 'token': token, 'expires_at': expiry}
            self.audit(q, venue, seat, 'held', f'{self.ttl}s temporary hold', now)
        q.execute('INSERT INTO seatledger_request VALUES (?, ?, ?, ?, ?)', (venue, key, seat, code, json.dumps(result)))
        return code, result

    def confirm(self, q, venue, body, key, now):
        token = body['token']
        row = q.execute('SELECT * FROM seatledger_hold WHERE venue=? AND token=?', (venue, token)).fetchone()
        if not row:
            return 409, {'error': 'Hold expired or was released'}
        if row['booked']:
            self.audit(q, venue, row['seat'], 'replayed', 'Original booking returned', now)
        else:
            q.execute('UPDATE seatledger_hold SET booked=1 WHERE venue=? AND token=?', (venue, token))
            self.audit(q, venue, row['seat'], 'booked', 'Booking confirmed', now)
        return 200, {'seat': row['seat'], 'state': 'booked'}

    def cancel(self, q, venue, body, key, now):
        token = body['token']
        prior = q.execute(
            'SELECT seat FROM seatledger_cancellation WHERE venue=? AND token=?', (venue, token)
        ).fetchone()
        if prior:
            self.audit(q, venue, prior['seat'], 'replayed', 'Original cancellation returned', now)
            return 200, {'seat': prior['seat'], 'state': 'canceled'}
        row = q.execute('SELECT * FROM seatledger_hold WHERE venue=? AND token=?', (venue, token)).fetchone()
        if not row:
            return 409, {'error': 'No active hold to release'}
        if row['booked']:
            return 409, {'error': 'A confirmed booking cannot be released as a hold'}
        q.execute('DELETE FROM seatledger_hold WHERE venue=? AND token=?', (venue, token))
        q.execute('INSERT INTO seatledger_cancellation VALUES (?, ?, ?)', (venue, token, row['seat']))
        self.audit(q, venue, row['seat'], 'canceled', 'Hold released; seat is open', now)
        return 200, {'seat': row['seat'], 'state': 'canceled'}
