"""Hosted web checks. PostgreSQL tests require a disposable test database."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
    import index as hosted
except ImportError:
    TestClient = hosted = None


@unittest.skipUnless(hosted, 'Optional web dependencies are not installed')
class MisconfigurationTests(unittest.TestCase):
    def test_asgi_requires_database_and_secret(self):
        with patch.dict(os.environ, {'VERCEL': '1', 'DATABASE_URL': '', 'SEATLEDGER_SESSION_SECRET': ''}):
            client = TestClient(hosted.app, base_url='https://demo.example.com')
            self.assertEqual(client.get('/').status_code, 503)
            self.assertEqual(client.get('/api/venue').status_code, 503)
            self.assertEqual(client.post('/api/hold', json={'seat': 'A1'}).status_code, 503)

    def test_secure_cookie_and_invalid_venue(self):
        config = {
            'VERCEL': '1',
            'DATABASE_URL': 'postgresql://127.0.0.1/disposable?sslmode=require',
            'SEATLEDGER_SESSION_SECRET': 'unit-test-only-not-a-live-secret-1234',
        }
        with patch.dict(os.environ, config):
            client = TestClient(hosted.app, base_url='https://demo.example.com')
            self.assertEqual(client.get('/api/venue').status_code, 401)
            response = client.get('/')
            self.assertEqual(response.status_code, 200)
            cookie = response.headers['set-cookie'].lower()
            for flag in ('__host-seatledger-venue=', 'httponly', 'secure', 'samesite=strict', 'path=/'):
                self.assertIn(flag, cookie)
            self.assertEqual(
                client.post('/api/hold', json={'seat': 'A1'}, headers={'origin': 'https://other.example.com'}).status_code,
                403,
            )
            self.assertEqual(
                client.post('/api/hold', content=b'x' * 5000, headers={'content-type': 'application/json'}).status_code,
                400,
            )
            client.cookies.clear()
            client.cookies.set('__Host-seatledger-venue', '0.' + '0' * 32 + '.' + '0' * 64)
            with patch('index.postgres') as store:
                self.assertEqual(client.get('/api/venue').status_code, 401)
                store.assert_not_called()


@unittest.skipUnless(hosted and os.getenv('SEATLEDGER_TEST_DATABASE_URL'), 'Optional standalone PostgreSQL test database is not configured')
class PostgresWebTests(unittest.TestCase):
    def setUp(self):
        config = {
            'VERCEL': '0',
            'DATABASE_URL': os.environ['SEATLEDGER_TEST_DATABASE_URL'],
            'SEATLEDGER_SESSION_SECRET': 'unit-test-only-not-a-live-secret-1234',
        }
        self.env = patch.dict(os.environ, config)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(hosted.postgres.cache_clear)
        self.a = TestClient(hosted.app, base_url='https://demo.example.com')
        self.b = TestClient(hosted.app, base_url='https://demo.example.com')
        self.assertEqual(self.a.get('/').status_code, 200)
        self.assertEqual(self.b.get('/').status_code, 200)
        self.assertNotEqual(self.a.cookies.get('__Host-seatledger-venue'), self.b.cookies.get('__Host-seatledger-venue'))

    def hold(self, client, seat, key):
        return client.post('/api/hold', json={'seat': seat}, headers={
            'Idempotency-Key': key, 'origin': 'https://demo.example.com', 'sec-fetch-site': 'same-origin',
        })

    def snapshot(self, client):
        response = client.get('/api/venue')
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_concurrent_race_replay_isolation_and_restart(self):
        keys = [f'request-{n}' for n in range(12)]
        with ThreadPoolExecutor(12) as pool:
            replies = list(pool.map(lambda key: self.hold(self.a, 'A1', key), keys))
        self.assertEqual(sorted(r.status_code for r in replies), [201] + [409] * 11)
        i, winner = next((i, r.json()) for i, r in enumerate(replies) if r.status_code == 201)
        token = winner['token']
        self.assertEqual(self.hold(self.a, 'A1', keys[i]).json(), winner)
        self.assertEqual(self.snapshot(self.a)['counts']['held'], 1)
        self.assertEqual(self.snapshot(self.b)['counts']['held'], 0)
        self.assertEqual(self.snapshot(self.b)['events'], [])
        self.assertEqual(self.b.post('/api/confirm', json={'token': token}).status_code, 409)
        self.assertEqual(self.hold(self.b, 'A1', keys[i]).status_code, 201)
        self.assertEqual(self.a.post('/api/confirm', json={'token': token}).status_code, 200)
        hosted.postgres.cache_clear()   # New cold process against the same DB.
        self.assertEqual(self.snapshot(self.a)['counts']['booked'], 1)
        self.assertEqual(self.snapshot(self.b)['counts']['held'], 1)

    def test_cancel_confirmation_race(self):
        token = self.hold(self.a, 'A2', 'request-cancel').json()['token']
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda route: self.a.post('/api/' + route, json={'token': token}), ('cancel', 'confirm')))
        self.assertEqual(sorted(r.status_code for r in replies), [200, 409])
        events = self.snapshot(self.a)['events']
        self.assertEqual(len([e for e in events if e['event'] in {'canceled', 'booked'}]), 1)
