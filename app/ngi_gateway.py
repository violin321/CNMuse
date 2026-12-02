"""Private, token-authenticated gateway to NGi's loopback native queue API.

Run in NGi's network namespace; publish no host port. The only writable mount is
the private gateway journal. No SSH credential, Docker socket or NGi config is
needed. Request bodies, upstream errors and authorization headers are not logged.
"""
from __future__ import annotations

import argparse
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
import threading
from urllib.parse import parse_qs, unquote, urlsplit

_MAX_BODY, _MAX_REPLY = 1024 * 1024, 16 * 1024 * 1024
_ID = re.compile(r'[A-Za-z0-9_-]{1,160}\Z')
_GET = {'/healthz', '/api/config/common', '/api/config/naming/test-cases',
        '/api/config/nfo', '/api/config/download', '/api/config/watermark',
        '/api/config/parser', '/api/mdcngi/organize/automatic/queue-capabilities',
        '/api/mdcngi/jobs'}
_POST = {'/api/mdcngi/filename/parse', '/api/mdcngi/media/probe',
         '/api/mdcngi/metadata/automatic/native/fetch',
         '/api/mdcngi/organize/plan', '/api/mdcngi/jobs/automatic'}


class GatewayError(ValueError):
    def __init__(self, reason, status=422):
        self.reason, self.status = reason, status
        super().__init__(reason)


def _absolute(value):
    if (not isinstance(value, str) or not value.startswith('/') or value == '/'
            or len(value) > 4096 or '\\' in value
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or any(p in {'', '.', '..'} for p in value.split('/')[1:])):
        raise GatewayError('invalid_source')
    return PurePosixPath(value)


def _source(value, root):
    path = _absolute(value)
    if path == root or not path.is_relative_to(root):
        raise GatewayError('source_outside_staging')
    return value


def _detail(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise GatewayError('invalid_detail_url')
    parsed = urlsplit(value)
    slug = parsed.path.removeprefix('/video/').removesuffix('/')
    try:
        decoded = unquote(slug, errors='strict')
    except UnicodeError:
        raise GatewayError('invalid_detail_url') from None
    if (parsed.scheme != 'https' or parsed.netloc != 'madouqu.com'
            or value != 'https://madouqu.com' + parsed.path
            or parsed.query or parsed.fragment or not parsed.path.startswith('/video/')
            or not parsed.path.endswith('/') or not decoded or decoded in {'.', '..'}
            or any(c in decoded for c in '/\\?#') or any(ord(c) < 32 for c in decoded)
            or re.search(r'%(?![0-9A-Fa-f]{2})', slug)):
        raise GatewayError('invalid_detail_url')


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GatewayError('duplicate_json_field', 400)
        result[key] = value
    return result


def validate_request(method, path, body, staging_root):
    """Validate the entire exposed surface before opening an upstream socket."""
    parsed = urlsplit(path)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if parsed.query:
        if (method != 'GET' or parsed.path != '/api/mdcngi/jobs' or set(query) != {'page', 'page_size'}
                or any(len(values) != 1 or not re.fullmatch(r'[1-9][0-9]{0,5}', values[0]) for values in query.values())
                or int(query['page_size'][0]) > 200):
            raise GatewayError('invalid_route', 404)
    if (parsed.fragment or path != parsed.path + ('?' + parsed.query if parsed.query else '') or '%' in path
            or '\\' in path or '//' in path):
        raise GatewayError('invalid_route', 404)
    if method == 'GET':
        if parsed.path not in _GET and not re.fullmatch(r'/api/mdcngi/jobs/job-[A-Za-z0-9_-]{1,156}', parsed.path):
            raise GatewayError('route_not_allowed', 404)
        if body is not None:
            raise GatewayError('unexpected_body', 400)
        return
    if method != 'POST' or path not in _POST:
        raise GatewayError('route_not_allowed', 405)
    if not isinstance(body, dict):
        raise GatewayError('invalid_json_body', 400)
    if path.endswith(('/filename/parse', '/media/probe')):
        if set(body) != {'source'}:
            raise GatewayError('invalid_source_request')
        _source(body['source'], staging_root)
    elif path.endswith('/native/fetch'):
        if (set(body) != {'number', 'category', 'detail_url', 'initial_dmm_cid'}
                or body['category'] != 'cn' or body['initial_dmm_cid'] is not None
                or not isinstance(body['number'], str) or not 1 <= len(body['number']) <= 512
                or any(ord(c) < 32 for c in body['number'])):
            raise GatewayError('invalid_metadata_request')
        _detail(body['detail_url'])
    elif path.endswith('/organize/plan'):
        required = {'source', 'test_case', 'extra_metadata', 'download_images',
                    'automatic_metadata_id', 'image_contract', 'download_sidecars',
                    'copy_subtitles', 'overwrite_subtitles'}
        if not required.issubset(body) or set(body) - required - {'filename_parse_id', 'media_probe_id'}:
            raise GatewayError('invalid_plan_request')
        source = _source(body['source'], staging_root)
        case = body['test_case']
        derived = case.get('derived_inputs') if isinstance(case, dict) else None
        extra = body['extra_metadata']
        if (not isinstance(derived, dict) or derived.get('source_path') != source
                or derived.get('parser_category') != 'cn' or not isinstance(extra, dict)
                or body['download_images'] is not True or body['download_sidecars'] is not False
                or type(body['copy_subtitles']) is not bool or body['overwrite_subtitles'] is not False
                or body['image_contract'] != 'native-v2'
                or not isinstance(body['automatic_metadata_id'], str)
                or not _ID.fullmatch(body['automatic_metadata_id'])):
            raise GatewayError('unsafe_plan_request')
        _detail(extra.get('website'))
        for key in ('filename_parse_id', 'media_probe_id'):
            if key in body and (not isinstance(body[key], str) or not _ID.fullmatch(body[key])):
                raise GatewayError('invalid_receipt')
    elif set(body) != {'plan_id'} or not isinstance(body['plan_id'], str) or not _ID.fullmatch(body['plan_id']):
        raise GatewayError('invalid_enqueue_request')


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, *, token_file, staging_root, state_file, upstream_port=19217):
        secret = Path(token_file)
        if secret.is_symlink() or secret.stat().st_mode & 0o077:
            raise GatewayError('token_file_not_private')
        token = secret.read_text().strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', token):
            raise GatewayError('invalid_gateway_token')
        self.token = ('Bearer ' + token).encode()
        self.staging_root = _absolute(staging_root)
        self.state_file, self.lock = Path(state_file), threading.Lock()
        if self.state_file.is_symlink():
            raise GatewayError('invalid_gateway_journal')
        self.plans = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        if (not isinstance(self.plans, dict) or any(not _ID.fullmatch(k)
                or _source(v, self.staging_root) != v for k, v in self.plans.items())):
            raise GatewayError('invalid_gateway_journal')
        self.upstream_port = upstream_port
        super().__init__(address, GatewayHandler)

    def approve(self, body, response):
        if (not isinstance(response, dict) or response.get('source') != body['source']
                or not isinstance(response.get('plan_id'), str) or not _ID.fullmatch(response['plan_id'])
                or not isinstance(response.get('automatic_metadata'), dict)
                or response['automatic_metadata'].get('receipt_id') != body['automatic_metadata_id']):
            raise GatewayError('invalid_upstream_plan', 502)
        with self.lock:
            plans = {**self.plans, response['plan_id']: body['source']}
            fd, temporary = tempfile.mkstemp(prefix='.gateway-', dir=self.state_file.parent)
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump(plans, stream, ensure_ascii=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.state_file)
                directory = os.open(self.state_file.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
                self.plans = plans
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)


class GatewayHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *_):
        pass

    def do_GET(self): self._handle()
    def do_POST(self): self._handle()
    def do_PUT(self): self._handle()
    def do_PATCH(self): self._handle()
    def do_DELETE(self): self._handle()
    def do_HEAD(self): self._handle()

    def _handle(self):
        self.close_connection = True
        try:
            auth = self.headers.get_all('Authorization') or []
            if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), self.server.token):
                raise GatewayError('unauthorized', 401)
            lengths = self.headers.get_all('Content-Length') or []
            if self.headers.get('Transfer-Encoding') or len(lengths) > 1:
                raise GatewayError('invalid_content_length', 400)
            size = int(lengths[0]) if lengths else 0
            if size < 0 or size > _MAX_BODY:
                raise GatewayError('body_too_large', 413)
            if self.command == 'POST' and (not lengths or self.headers.get_content_type() != 'application/json'):
                raise GatewayError('json_required', 400)
            raw = self.rfile.read(size) if size else b''
            if len(raw) != size:
                raise GatewayError('incomplete_body', 400)
            if self.command == 'GET' and raw:
                raise GatewayError('unexpected_body', 400)
            body = json.loads(raw, object_pairs_hook=_object) if raw else None
            validate_request(self.command, self.path, body, self.server.staging_root)
            if self.path == '/healthz':
                status, data = 200, b'{"status":"ready"}'
            else:
                if self.path == '/api/mdcngi/jobs/automatic':
                    with self.server.lock:
                        if body['plan_id'] not in self.server.plans:
                            raise GatewayError('plan_not_approved', 409)
                connection = http.client.HTTPConnection('127.0.0.1', self.server.upstream_port, timeout=120)
                try:
                    connection.request(self.command, self.path, body=raw or None,
                                       headers={'Content-Type': 'application/json', 'Accept': 'application/json'})
                    response = connection.getresponse()
                    data, status = response.read(_MAX_REPLY + 1), response.status
                    if len(data) > _MAX_REPLY:
                        raise GatewayError('upstream_reply_too_large', 502)
                    try:
                        value = json.loads(data) if data else None
                    except (ValueError, UnicodeError):
                        raise GatewayError('invalid_upstream_reply', 502) from None
                    if self.path == '/api/mdcngi/organize/plan' and status == 200:
                        self.server.approve(body, value)
                finally:
                    connection.close()
            self._reply(status, data)
        except GatewayError as error:
            self._reply(error.status, json.dumps({'error': error.reason}).encode())
        except (ValueError, UnicodeError):
            self._reply(400, b'{"error":"invalid_request"}')
        except Exception:
            self._reply(503, b'{"error":"gateway_unavailable"}')

    def _reply(self, status, data):
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--token-file', required=True)
    parser.add_argument('--staging-root', required=True)
    parser.add_argument('--state-file', required=True)
    parser.add_argument('--bind', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=19229)
    args = parser.parse_args()
    GatewayServer((args.bind, args.port), token_file=args.token_file,
                  staging_root=args.staging_root, state_file=args.state_file).serve_forever()


if __name__ == '__main__':
    main()
