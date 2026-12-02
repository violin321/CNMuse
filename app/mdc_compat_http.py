"""Private HTTP entry point for a configured, explicitly bounded MDC adapter."""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs, urlsplit

from app.mdc_compat import (COMPAT_VERSION, CompatibilityEngine, CompatError, _IMAGE_ROUTE,
                            image_path, render_detail, render_search, taxonomy_connection)


class CompatibilityServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, *, engine, public_base, audit_path=None):
        self.engine = engine
        self.public_base = public_base.rstrip('/')
        self.audit_path = Path(audit_path) if audit_path else None
        self.audit_lock = threading.Lock()
        super().__init__(address, CompatibilityHandler)

    def audit(self, record):
        if self.audit_path:
            with self.audit_lock, self.audit_path.open('a') as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + '\n')


class CompatibilityHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        parsed = urlsplit(self.path)
        status, kind, data = 404, 'application/json', b'{"error":"unknown_route"}'
        record = {'method': self.command, 'path': parsed.path, 'status': 404}
        try:
            if parsed.fragment:
                raise CompatError('invalid_request')
            if parsed.path == '/healthz' and not parsed.query:
                status, kind, data = 200, 'application/json', json.dumps({'status': 'ready', 'version': COMPAT_VERSION, 'country_output': 'requires_mdc_task_policy'}).encode()
            elif parsed.path == '/' and parsed.query:
                query = parse_qs(parsed.query, keep_blank_values=True)
                if set(query) != {'s'} or len(query['s']) != 1:
                    raise CompatError('invalid_search_query')
                mapping = self.server.engine.mapping_for_number(query['s'][0])
                work = self.server.engine.work(mapping.source_code)
                data, kind, status = render_search(work, self.server.public_base).encode(), 'text/html; charset=utf-8', 200
                record.update(work.evidence())
                record['route'] = 'search'
            elif (match := re.fullmatch(r'/video/([A-Za-z0-9_-]+)/?', parsed.path)) and not parsed.query:
                work = self.server.engine.work(match.group(1))
                data, kind, status = render_detail(work, self.server.public_base).encode(), 'text/html; charset=utf-8', 200
                record.update(work.evidence())
                record['route'] = 'detail'
            elif (match := _IMAGE_ROUTE.fullmatch(parsed.path)) and not parsed.query:
                work = self.server.engine.work(match.group(1))
                if parsed.path != image_path(work):
                    raise CompatError('image_revision_mismatch')
                data, kind, status = work.image.data, work.image.content_type, 200
                record.update({'route': 'image', 'source_code': work.mapping.source_code, 'image_sha256': work.image.sha256})
        except CompatError as error:
            status = 404 if error.reason.startswith('unmapped_') else 422
            data = json.dumps({'error': error.reason}).encode()
            kind = 'application/json'
            record['error'] = error.reason
        except Exception:
            status, kind, data = 503, 'application/json', b'{"error":"compat_unavailable"}'
            record['error'] = 'compat_unavailable'
        record['status'] = status
        self.server.audit(record)
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if not head:
            self.wfile.write(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--taxonomy', required=True, type=Path)
    parser.add_argument('--public-base', required=True)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--audit-log', type=Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    taxonomy = taxonomy_connection(json.loads(args.taxonomy.read_text()))
    engine = CompatibilityEngine(config, taxonomy=taxonomy)
    CompatibilityServer((args.bind, args.port), engine=engine, public_base=args.public_base,
                        audit_path=args.audit_log).serve_forever()


if __name__ == '__main__':
    main()
