import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from app import make_server
from seatstore import SeatStore

class TestCheckout(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now=100
        self.server=make_server(Path(self.temp.name)/'test.sqlite3',ttl=30,clock=lambda:self.now)
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={'poll_interval':0.01},daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.url=f'http://127.0.0.1:{self.server.server_port}'

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def api(self,route,body=None,key=''):
        req=Request(self.url+route,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json','Idempotency-Key':key})
        try: r=urlopen(req,timeout=3)
        except HTTPError as e: r=e
        with r: return r.status,json.load(r)

    def test_frontend_and_inventory(self):
        with urlopen(self.url,timeout=3) as r: self.assertIn(b'Race two buyers',r.read())
        self.assertEqual(len(self.api('/api/seats')[1]['seats']),24)

    def test_race_and_confirm(self):
        gate=threading.Barrier(2,timeout=3)
        def hold(key):
            gate.wait()
            return self.api('/api/hold',{'seat':'A1'},key)
        with ThreadPoolExecutor(2) as pool: results=list(pool.map(hold,['request-a','request-b']))
        self.assertEqual(sorted(code for code,_ in results),[201,409])
        token=next(body['token'] for code,body in results if code==201)
        for _ in range(2): self.assertEqual(self.api('/api/confirm',{'token':token}),(200,{'seat':'A1','state':'booked'}))
        self.assertEqual(self.api('/api/hold',{'seat':'A1'},'request-c')[0],409)

    def test_idempotency_expiry_and_validation(self):
        old=self.api('/api/hold',{'seat':'A1'},'request-1')
        self.now=130
        self.assertEqual(self.api('/api/hold',{'seat':'A1'},'request-1'),old)
        self.assertEqual(self.api('/api/hold',{'seat':'A2'},'request-1')[0],409)
        self.assertEqual(self.api('/api/confirm',{'token':old[1]['token']})[0],409)
        self.assertEqual(self.api('/api/hold',{'seat':'A1'},'request-2')[0],201)
        self.assertEqual(self.api('/api/hold',{'seat':'Z9'},'request-3')[0],400)

    def test_burst_and_losing_request_replay(self):
        keys = [f'burst-{index:02}' for index in range(12)]
        gate = threading.Barrier(len(keys), timeout=3)

        def hold(key):
            gate.wait()
            return self.api('/api/hold', {'seat': 'B2'}, key)

        with ThreadPoolExecutor(len(keys)) as pool:
            results = list(pool.map(hold, keys))
        self.assertEqual([code for code, _ in results].count(201), 1)
        self.assertEqual([code for code, _ in results].count(409), 11)
        winner = next(body for code, body in results if code == 201)
        loser = next(key for key, (code, _) in zip(keys, results) if code == 409)
        self.assertEqual(self.api('/api/cancel', {'token': winner['token']})[0], 200)
        self.assertEqual(self.api('/api/hold', {'seat': 'B2'}, loser)[0], 409)
        self.assertEqual(self.api('/api/hold', {'seat': 'B2'}, 'new-key-01')[0], 201)
        venue = self.api('/api/venue')[1]
        self.assertEqual(venue['counts'], {'open': 23, 'held': 1, 'booked': 0})
        self.assertNotIn(winner['token'], json.dumps(venue))

    def test_confirm_cancel_race_has_one_transition(self):
        hold = self.api('/api/hold', {'seat': 'A2'}, 'request-2')[1]
        gate = threading.Barrier(2, timeout=3)

        def act(route):
            gate.wait()
            return self.api(route, {'token': hold['token']})

        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(act, ['/api/confirm', '/api/cancel']))
        self.assertEqual(sorted(code for code, _ in replies), [200, 409])
        self.assertEqual(
            [event['event'] for event in self.api('/api/venue')[1]['events'] if event['event'] in ('booked', 'canceled')],
            ['booked' if replies[0][0] == 200 else 'canceled'],
        )

    def test_cancel_retry_cannot_touch_new_hold(self):
        old = self.api('/api/hold', {'seat': 'A2'}, 'request-2')[1]
        canceled = (200, {'seat': 'A2', 'state': 'canceled'})
        self.assertEqual(self.api('/api/cancel', {'token': old['token']}), canceled)
        new = self.api('/api/hold', {'seat': 'A2'}, 'request-3')[1]
        self.assertNotEqual(old['token'], new['token'])
        self.assertEqual(self.api('/api/cancel', {'token': old['token']}), canceled)
        self.assertEqual(self.api('/api/confirm', {'token': new['token']})[0], 200)
        self.assertEqual(self.api('/api/cancel', {'token': new['token']})[0], 409)

    def test_expiry_is_visible_before_write_and_recorded_only_once(self):
        self.api('/api/hold', {'seat': 'D6'}, 'request-1')
        self.now = 130
        for _ in range(2):
            venue = self.api('/api/venue')[1]
            self.assertEqual(venue['counts'], {'open': 24, 'held': 0, 'booked': 0})
            expiry = [e for e in venue['events'] if e['event'] == 'expired']
            self.assertEqual(len(expiry), 1)
            self.assertEqual(expiry[0]['seat'], 'D6')
        self.api('/api/hold', {'seat': 'D6'}, 'request-2')
        events = self.api('/api/venue')[1]['events']
        self.assertEqual([e['event'] for e in events], ['held', 'expired', 'held'])
        self.assertEqual(self.api('/api/cancel', {'token': 4})[0], 400)


    def test_original_sqlite_data_is_migrated_once(self):
        path = Path(self.temp.name) / 'old.sqlite3'
        token = '0123456789abcdef0123456789abcdef'
        body = json.dumps({'seat': 'B2', 'token': token, 'expires_at': 105})
        with sqlite3.connect(path) as conn:
            conn.executescript('''
                CREATE TABLE holds(seat TEXT PRIMARY KEY, token TEXT UNIQUE, expiry REAL, booked INTEGER);
                CREATE TABLE requests(key TEXT PRIMARY KEY, seat TEXT, code INTEGER, body TEXT);
                CREATE TABLE audit(
                    id INTEGER PRIMARY KEY, seat TEXT, event TEXT, detail TEXT, occurred_at REAL
                );
            ''')
            conn.execute('INSERT INTO holds VALUES (?, ?, 105, 1)', ('B2', token))
            conn.execute('INSERT INTO requests VALUES (?, ?, 201, ?)', ('old-request-key', 'B2', body))
            conn.execute("INSERT INTO audit VALUES (1, 'B2', 'booked', 'Legacy booking', 100)")
        for _ in range(2):
            old = SeatStore(path, clock=lambda: 131)
            self.assertEqual(old.snapshot()['counts']['booked'], 1)
            self.assertEqual(len([e for e in old.snapshot()['events'] if e['event'] == 'booked']), 1)
            self.assertEqual(old.act('hold', {'seat': 'B2'}, 'old-request-key'), (201, json.loads(body)))
