import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from app import make_server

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
