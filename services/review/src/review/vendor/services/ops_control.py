"""Opt-in durable instruction-request control; legacy Translation/DPO bypass it.

Cancellation acknowledges only after the issued chunk request actually exits.
External model compute is not claimed stopped by closing an HTTP connection.
"""
import asyncio
import fcntl
import hashlib
import hmac
import json
import os
import sqlite3
import time
from pathlib import Path
from fastapi import HTTPException


class RequestControl:
    def __init__(self, root=None):
        self.root = Path(root or os.getenv('OPS_REQUEST_ROOT', '/data/ops-requests'))

    def connect(self):
        self.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.root / 'requests.sqlite', timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, fingerprint TEXT, status TEXT NOT NULL, response TEXT, updated REAL NOT NULL)')
        return conn

    def check(self, token):
        expected = os.getenv('OPS_SERVICE_TOKEN', '')
        if not expected or not hmac.compare_digest(token or '', expected):
            raise HTTPException(403, 'service authorization required')

    @staticmethod
    def key(operation):
        if not operation or len(operation) > 128:
            raise HTTPException(422, 'invalid operation id')
        return hashlib.sha256(operation.encode()).hexdigest()

    def status(self, key):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM requests WHERE id=?', (key,)).fetchone()
        return dict(row) if row else None

    def cancel(self, operation):
        key = self.key(operation)
        with self.connect() as conn:
            conn.execute("INSERT INTO requests(id,status,updated) VALUES (?,'cancelled',?) ON CONFLICT(id) DO UPDATE SET status=CASE WHEN requests.status IN ('completed','failed','cancelled') THEN requests.status ELSE 'cancel_requested' END,updated=excluded.updated", (key, time.time()))
        return {'operation_id': operation, 'status': self.status(key)['status']}

    async def execute(self, request, payload, work):
        operation = request.headers.get('X-Operation-ID')
        if not operation:
            return await work()
        self.check(request.headers.get('X-Service-Token'))
        key = self.key(operation)
        # Telemetry run IDs are observational, not part of the generation request
        # identity. A worker retry can legitimately assign a new telemetry ID.
        import copy
        semantic = copy.deepcopy(payload)
        metadata = semantic.get('metadata')
        if isinstance(metadata, dict):
            metadata.pop('telemetry_run_id', None)
        semantic.pop('telemetry_run_id', None)
        fingerprint = hashlib.sha256(json.dumps(semantic, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / (key + '.lock')).open('a') as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.25)
            old = await asyncio.to_thread(self.status, key)
            if old:
                if old['fingerprint'] and old['fingerprint'] != fingerprint:
                    raise HTTPException(409, 'operation id reused with different input')
                if old['status'] in {'cancelled', 'cancel_requested'}:
                    raise HTTPException(409, 'operation cancelled')
                if old['response'] is not None:
                    return json.loads(old['response'])
                # The file lease is free, so an old running owner is gone. Do not
                # silently reissue potentially billable work with unknown effects.
                raise HTTPException(409, 'previous service attempt interrupted; explicit retry required')
            with self.connect() as conn:
                conn.execute("INSERT INTO requests(id,fingerprint,status,updated) VALUES (?,?,'running',?)", (key, fingerprint, time.time()))
            try:
                result = await work()
            except BaseException:
                with self.connect() as conn:
                    conn.execute("UPDATE requests SET status=CASE WHEN status='cancel_requested' THEN 'cancelled' ELSE 'failed' END, updated=? WHERE id=?", (time.time(), key))
                raise
            with self.connect() as conn:
                current = conn.execute('SELECT status FROM requests WHERE id=?', (key,)).fetchone()[0]
                cancelled = current == 'cancel_requested'
                conn.execute('UPDATE requests SET status=?,response=?,updated=? WHERE id=?',
                    ('cancelled' if cancelled else 'completed', None if cancelled else json.dumps(result, ensure_ascii=False), time.time(), key))
            if cancelled:
                raise HTTPException(409, 'operation cancelled; result discarded')
            return result


def install_routes(app, control):
    from fastapi import Request
    # Avoid postponed annotation name lookup against a local Request binding.
    async def cancel(operation: str, request: Request):
        control.check(request.headers.get('X-Service-Token'))
        return await asyncio.to_thread(control.cancel, operation)
    app.add_api_route('/v1/ops/requests/{operation}/cancel', cancel, methods=['POST'])
    async def capabilities(request: Request):
        control.check(request.headers.get('X-Service-Token'))
        return {'control_version': 1, 'cancel_boundary': 'issued chunk exits', 'idempotency': 'durable'}
    app.add_api_route('/v1/ops/capabilities', capabilities, methods=['GET'])


class ServiceTokenMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and scope.get('path') not in {'/health','/ready'} and os.getenv('OPS_REQUIRE_SERVICE_AUTH','false').lower() == 'true':
            from starlette.responses import JSONResponse
            headers = {k.decode().lower():v.decode() for k,v in scope.get('headers',[])}
            expected = os.getenv('OPS_SERVICE_TOKEN','')
            if not expected or not hmac.compare_digest(headers.get('x-service-token',''),expected):
                return await JSONResponse({'detail':'service authorization required'},status_code=403)(scope,receive,send)
        await self.app(scope,receive,send)
