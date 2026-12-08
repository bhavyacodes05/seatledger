import argparse
import json
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

SEATS = [f'{row}{n}' for row in 'ABCD' for n in range(1,7)]

def make_server(db, port=0, ttl=30, clock=time.time):
    def connect():
        con = sqlite3.connect(db, timeout=5)
        con.row_factory = sqlite3.Row
        return con
    with closing(connect()) as con:
        con.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS holds(seat TEXT PRIMARY KEY, token TEXT UNIQUE, expiry REAL, booked INTEGER);
        CREATE TABLE IF NOT EXISTS requests(key TEXT PRIMARY KEY, seat TEXT, code INTEGER, body TEXT);''')
    html = Path(__file__).with_name('index.html').read_bytes()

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
            if self.path != '/api/seats':
                return self.reply(404, {'error':'Not found'})
            with closing(connect()) as con:
                rows = {r['seat']:r for r in con.execute('SELECT * FROM holds')}
            now = clock()
            def state(s):
                r = rows.get(s)
                return 'booked' if r and r['booked'] else 'held' if r and r['expiry']>now else 'open'
            self.reply(200, {'seats':[{'seat':s,'state':state(s)} for s in SEATS]})

        def do_POST(self):
            if self.path not in ('/api/hold','/api/confirm'):
                return self.reply(404, {'error':'Not found'})
            try:
                length = int(self.headers.get('Content-Length','0'))
                if not 0 < length <= 4096 or self.headers.get_content_type() != 'application/json':
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeError):
                return self.reply(400, {'error':'Send a JSON object up to 4 KB'})
            try:
                with closing(connect()) as con, con:
                    con.execute('BEGIN IMMEDIATE')
                    result = self.hold(con,body) if self.path == '/api/hold' else self.confirm(con,body)
            except sqlite3.OperationalError:
                result = (503, {'error':'Database busy; retry with the same key'})
            self.reply(*result)

        def hold(self, con, body):
            seat, key = body.get('seat'), self.headers.get('Idempotency-Key','')
            if seat not in SEATS or not 8<=len(key)<=120:
                return 400, {'error':'Valid seat and request key required'}
            prior = con.execute('SELECT * FROM requests WHERE key=?',(key,)).fetchone()
            if prior:
                return (prior['code'], json.loads(prior['body'])) if prior['seat']==seat else (409, {'error':'Key belongs to another seat'})
            current = con.execute('SELECT * FROM holds WHERE seat=?',(seat,)).fetchone()
            now = clock()
            if current and (current['booked'] or current['expiry']>now):
                code, result = 409, {'error':f'{seat} is already held or booked'}
            else:
                token, expiry = uuid4().hex, now+ttl
                con.execute('INSERT INTO holds VALUES (?,?,?,0) ON CONFLICT(seat) DO UPDATE SET token=excluded.token, expiry=excluded.expiry, booked=0',(seat,token,expiry))
                code, result = 201, {'seat':seat,'token':token,'expires_at':expiry}
            con.execute('INSERT INTO requests VALUES (?,?,?,?)',(key,seat,code,json.dumps(result)))
            return code, result

        def confirm(self, con, body):
            token = body.get('token')
            if not isinstance(token,str) or len(token)!=32:
                return 400, {'error':'Hold token required'}
            row = con.execute('SELECT * FROM holds WHERE token=?',(token,)).fetchone()
            if not row or (not row['booked'] and row['expiry']<=clock()):
                return 409, {'error':'Hold expired or was replaced'}
            con.execute('UPDATE holds SET booked=1 WHERE token=?',(token,))
            return 200, {'seat':row['seat'],'state':'booked'}
    return ThreadingHTTPServer(('127.0.0.1',port),Handler)

if __name__=='__main__':
    p=argparse.ArgumentParser(description='Local transactional ticketing demo')
    p.add_argument('--port',type=int,default=8101)
    p.add_argument('--db',default='seatledger.sqlite3')
    p.add_argument('--hold-seconds',type=int,default=30,choices=range(1,901),metavar='1..900')
    args=p.parse_args()
    with make_server(args.db,args.port,args.hold_seconds) as s:
        print(f'SeatLedger: http://127.0.0.1:{s.server_port}',flush=True)
        try: s.serve_forever()
        except KeyboardInterrupt: pass
