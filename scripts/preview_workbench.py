#!/usr/bin/env python3
"""Loopback-only read-only preview of the real app, using an isolated DB snapshot.

No scheduler or queue worker is started. Outbound clients and mutation routes are
blocked in this process; the original database and OVH are never modified.
"""
import argparse
import os
from pathlib import Path
import sqlite3
import sys
from contextlib import asynccontextmanager

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=8789)
    args = parser.parse_args()
    source = ROOT / 'data/madou_crawler.db'
    destination = ROOT / 'data/local-workbench-preview'
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / 'madou_crawler.db'
    if source.exists():
        with sqlite3.connect(f'file:{source}?mode=ro', uri=True) as src, sqlite3.connect(target) as dst:
            src.backup(dst)
    os.environ['DATA_DIR'] = str(destination)
    os.environ['CNMUSE_RELEASE_CHANNEL'] = 'local-preview'
    os.environ['CNMUSE_BUILD'] = 'workbench-preview'
    os.environ.pop('CNMUSE_USERNAME', None)
    os.environ.pop('CNMUSE_PASSWORD', None)
    from app.database import init_db, get_db
    init_db()
    # Preview never needs any credentials. Do this only to the copied database.
    with get_db() as conn:
        conn.execute('DELETE FROM auth_credentials')
        conn.execute('DELETE FROM system_settings')
    from fastapi.responses import JSONResponse, HTMLResponse
    from app.api import app

    @asynccontextmanager
    async def readonly_lifespan(_app):
        yield
    app.router.lifespan_context = readonly_lifespan

    # Block any accidental remote read/write even if a GET handler invokes it.
    import requests
    def no_network(*_args, **_kwargs):
        raise RuntimeError('本地只读预览不会连接外部服务')
    requests.sessions.Session.request = no_network

    safe_prefixes = ('/static/', '/api/workbench', '/api/actors', '/api/videos', '/api/tasks', '/api/jobs')
    safe_exact = {'/', '/healthz', '/favicon.svg', '/favicon.ico', '/api/stats', '/api/settings', '/api/version', '/api/studios', '/api/account', '/api/logs'}
    # Some detail GETs call remote services or enqueue refreshes. Explicitly deny.
    remote_fragments = ('collection-review', 'collection-leftovers', 'shared-resource', '/preview', '/nfo', 'external', 'screenshot', 'image-proxy', 'cover')

    @app.middleware('http')
    async def preview_boundary(request, call_next):
        path = request.url.path
        if request.method not in ('GET', 'HEAD') or not (path in safe_exact or path.startswith(safe_prefixes)) or (not path.startswith('/static/') and any(x in path for x in remote_fragments)):
            return JSONResponse({'detail': '本地只读预览：不会提交真实任务、修改配置或调用远端服务。'}, status_code=409)
        response = await call_next(request)
        if path == '/':
            body = b''.join([chunk async for chunk in response.body_iterator]).decode('utf-8')
            banner = '<div style="padding:8px 16px;background:#272b33;color:#f1f5f9;text-align:center;font:12px/1.5 system-ui">本地只读预览 · 本机数据库快照（非 OVH 实时状态） · 未启动调度和转存</div>'
            body = body.replace('<div id="app"', banner + '<div id="app"', 1)
            headers = dict(response.headers)
            headers.pop('content-length', None)
            return HTMLResponse(body, status_code=response.status_code, headers=headers)
        return response

    import uvicorn
    print(f'Preview: http://127.0.0.1:{args.port}/?view=workbench', flush=True)
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False)

if __name__ == '__main__':
    main()
