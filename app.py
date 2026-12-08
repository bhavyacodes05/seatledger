"""Dependency-free, loopback-only SeatLedger CLI."""
import argparse
import json
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from seatstore import SeatStore

INDEX = Path(__file__).with_name('index.html')
OPERATIONS = {'hold', 'confirm', 'cancel'}
HEADERS = {
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
}


class VenueServer(ThreadingHTTPServer):
    request_queue_size = 32


def make_server(db, port=0, ttl=30, clock=time.time):
    store = SeatStore(db, ttl, clock)
    html = INDEX.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, code, body, kind='application/json'):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', kind + '; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            for name, value in HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == '/':
                return self.reply(200, html, 'text/html')
            if self.path == '/api/venue':
                return self.reply(200, store.snapshot())
            if self.path == '/api/seats':
                seats = [dict(seat=s['seat'], state=s['state']) for s in store.snapshot()['seats']]
                return self.reply(200, {'seats': seats})
            self.reply(404, {'error': 'Not found'})

        def do_POST(self):
            operation = self.path.removeprefix('/api/')
            if self.path != '/api/' + operation or operation not in OPERATIONS:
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
                result = store.act(operation, body, self.headers.get('Idempotency-Key', ''))
            except sqlite3.OperationalError:
                result = (503, {'error': 'Database busy; retry the same action'})
            self.reply(*result)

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
