"""Offline checks against the exact deployment image; all data is temporary."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile

temporary = tempfile.TemporaryDirectory()
os.environ['AGENT_HOME'] = temporary.name
sys.path.insert(0, '/app')
from fastapi import FastAPI
from sqlalchemy import select
from app.db import init_db, SessionLocal, engine
from app.models import User
from app.api.auth import hash_password, router as auth_router
from app.api.open_api import open_app
from app.api.tasks import create_task_core

init_db()
password = secrets.token_urlsafe(24)
with SessionLocal() as session:
    session.add(User(username='deployment-test', password_hash=hash_password(password), quota_total=10))
    session.commit()
website = FastAPI()
website.include_router(auth_router)


async def request(app, method, path, body=None, token=None):
    raw = json.dumps(body).encode() if body is not None else b''
    headers = [(b'content-type', b'application/json')]
    if token:
        headers.append((b'authorization', ('Bearer ' + token).encode()))
    scope = {'type':'http', 'asgi':{'version':'3.0'}, 'http_version':'1.1',
             'method':method, 'scheme':'http', 'path':path, 'raw_path':path.encode(),
             'query_string':b'', 'root_path':'', 'headers':headers,
             'server':('testserver',80), 'client':('127.0.0.1',1234)}
    messages = []
    async def receive():
        return {'type':'http.request', 'body':raw, 'more_body':False}
    async def send(message):
        messages.append(message)
    await app(scope, receive, send)
    status = next(m['status'] for m in messages if m['type']=='http.response.start')
    content = b''.join(m.get('body',b'') for m in messages if m['type']=='http.response.body')
    return status, json.loads(content) if content else None


async def check():
    status, _ = await request(website, 'POST', '/api/login', {'username':'deployment-test', 'password':password})
    assert status == 200, ('website login', status)
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.username=='deployment-test'))
        task = create_task_core(session, user.id, 'https://douyin.com/offline-test')
        assert task.id
    _, schema = await request(open_app, 'GET', '/openapi.json')
    assert '/oauth/token' in schema['paths']
    if sys.argv[1] == 'baseline':
        assert '/desktop/login' not in schema['paths']
        print('BASELINE_OK: website login, legacy create, OAuth routes; temporary DB only')
        return
    assert '/desktop/login' in schema['paths']
    assert 'idempotency_key' in schema['components']['schemas']['OpenTaskIn']['properties']
    status, tokens = await request(open_app, 'POST', '/desktop/login', {'username':'deployment-test','password':password})
    assert status == 200, ('desktop login', status)
    body = {'url':'https://douyin.com/offline-test-2','idempotency_key':'deployment-test-request'}
    first_status, first = await request(open_app, 'POST', '/v1/tasks', body, tokens['access_token'])
    again_status, again = await request(open_app, 'POST', '/v1/tasks', body, tokens['access_token'])
    assert first_status == again_status == 200 and first['task_id'] == again['task_id']
    with SessionLocal() as session:
        assert session.scalar(select(User.quota_used).where(User.username=='deployment-test')) == 2
    bad_status, _ = await request(open_app, 'POST', '/v1/tasks', {**body,'url':'https://douyin.com/different'}, tokens['access_token'])
    assert bad_status == 409
    status, fresh = await request(open_app, 'POST', '/desktop/refresh', {'refresh_token':tokens['refresh_token']})
    assert status == 200
    status, _ = await request(open_app, 'POST', '/desktop/refresh', {'refresh_token':tokens['refresh_token']})
    assert status == 401
    status, _ = await request(open_app, 'POST', '/desktop/logout', {'refresh_token':fresh['refresh_token']})
    assert status == 200
    status, _ = await request(open_app, 'GET', '/v1/tasks', token=fresh['access_token'])
    assert status == 401
    print('MODIFIED_OK: website compatibility, desktop login/refresh/logout, idempotency and quota; temporary DB only')


try:
    asyncio.run(check())
finally:
    engine.dispose()
    temporary.cleanup()
