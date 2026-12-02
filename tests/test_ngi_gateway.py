"""Exercise the private gateway's actual HTTP boundary and durable allowlist."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest

from app.ngi_gateway import GatewayServer


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.reply()

    def do_POST(self):
        self.reply()

    def reply(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0'))) or b'null')
        self.server.requests.append((self.command, self.path, body, dict(self.headers)))
        value = {'ok': True}
        if self.path == '/api/mdcngi/organize/plan':
            value = {'plan_id': 'plan-123', 'source': body['source'],
                     'automatic_metadata': {'receipt_id': body['automatic_metadata_id']}}
            value.update(getattr(self.server, 'plan_override', {}))
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.token = 'a' * 64
        self.token_file = self.root / 'token'
        self.token_file.write_text(self.token + '\n')
        self.token_file.chmod(0o600)
        self.journal = self.root / 'plans.json'
        self.upstream = ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        self.upstream.requests = []
        self.thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.thread.start()
        self.start_gateway()

    def start_gateway(self):
        self.gateway = GatewayServer(('127.0.0.1', 0), token_file=self.token_file,
                                     staging_root='/CloudNAS/staging', state_file=self.journal,
                                     upstream_port=self.upstream.server_port)
        self.gateway_thread = threading.Thread(target=self.gateway.serve_forever, daemon=True)
        self.gateway_thread.start()

    def stop_gateway(self):
        self.gateway.shutdown()
        self.gateway.server_close()
        self.gateway_thread.join()

    def tearDown(self):
        self.stop_gateway()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.thread.join()
        self.temp.cleanup()

    def call(self, method, path, body=None, token=True, raw=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + self.token
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            connection.close()

    def plan(self):
        return {'source': '/CloudNAS/staging/work/file.mp4',
                'test_case': {'derived_inputs': {'source_path': '/CloudNAS/staging/work/file.mp4',
                                                'parser_category': 'cn'}},
                'extra_metadata': {'website': 'https://madouqu.com/video/tx4/'},
                'download_images': True, 'automatic_metadata_id': 'automatic-metadata-123',
                'image_contract': 'native-v2', 'download_sidecars': False,
                'copy_subtitles': True, 'overwrite_subtitles': False,
                'filename_parse_id': 'filename-123', 'media_probe_id': 'media-123'}

    def test_unauthorized_never_contacts_upstream(self):
        status, body = self.call('GET', '/api/config/common', token=False)
        self.assertEqual((status, body), (401, {'error': 'unauthorized'}))
        self.assertEqual(self.upstream.requests, [])

    def test_safe_reads_strip_caller_authorization(self):
        self.assertEqual(self.call('GET', '/api/config/common'), (200, {'ok': True}))
        self.assertNotIn('Authorization', self.upstream.requests[0][3])
        self.assertEqual(self.call('GET', '/healthz'), (200, {'status': 'ready'}))
        self.assertEqual(len(self.upstream.requests), 1)

    def test_mutation_and_route_bypass_are_closed(self):
        for method, path in [('PUT', '/api/config/common'), ('POST', '/api/manual-jobs'),
                             ('POST', '/api/mdcngi/jobs/job-123/retry'),
                             ('GET', '/api/file_tree'), ('GET', '/api/config/common?x=1'),
                             ('GET', '/api/mdcngi/jobs/%2e%2e'), ('HEAD', '/api/config/common')]:
            with self.subTest(method=method, path=path):
                self.assertGreaterEqual(self.call(method, path, {})[0], 400)
        self.assertEqual(self.upstream.requests, [])

    def test_source_scope_rejects_sibling_and_traversal_before_probe(self):
        for source in ['/CloudNAS/staging-other/file.mp4', '/CloudNAS/staging/../file.mp4',
                       '/CloudNAS/staging', '/CloudNAS/staging//file.mp4',
                       '/CloudNAS/staging/work\\file.mp4']:
            self.assertEqual(self.call('POST', '/api/mdcngi/media/probe', {'source': source})[0], 422)
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual(self.call('POST', '/api/mdcngi/media/probe',
                                   {'source': '/CloudNAS/staging/work/file.mp4'})[0], 200)

    def test_metadata_url_cannot_address_arbitrary_host_or_path(self):
        body = {'number': 'TX4', 'category': 'cn', 'initial_dmm_cid': None}
        for url in ['http://madouqu.com/video/tx4/', 'https://madouqu.com.evil/video/tx4/',
                    'https://user@madouqu.com/video/tx4/', 'https://madouqu.com/video/tx4/?x=1',
                    'https://madouqu.com/video/%2fetc/', 'https://madouqu.com/video/../',
                    'https://madouqu.com/video/%zz/', 'https://madouqu.com/video/tx4/?',
                    'https://madouqu.com/video/tx4/#']:
            self.assertEqual(self.call('POST', '/api/mdcngi/metadata/automatic/native/fetch',
                                       {**body, 'detail_url': url})[0], 422)
        self.assertEqual(self.upstream.requests, [])
        self.assertEqual(self.call('POST', '/api/mdcngi/metadata/automatic/native/fetch',
                                   {**body, 'detail_url': 'https://madouqu.com/video/tx4/'})[0], 200)

    def test_strict_plan_and_receipt_cannot_be_disabled(self):
        for key, value in [('download_images', False), ('download_sidecars', True),
                           ('overwrite_subtitles', True), ('image_contract', 'legacy'),
                           ('automatic_metadata_id', ''), ('arbitrary_target', '/etc')]:
            body = self.plan()
            body[key] = value
            self.assertEqual(self.call('POST', '/api/mdcngi/organize/plan', body)[0], 422)
        body = self.plan()
        body['test_case']['derived_inputs']['source_path'] = '/CloudNAS/staging/another.mp4'
        self.assertEqual(self.call('POST', '/api/mdcngi/organize/plan', body)[0], 422)
        self.assertEqual(self.upstream.requests, [])

    def test_only_gateway_reviewed_plan_can_enqueue_even_after_restart(self):
        endpoint = '/api/mdcngi/jobs/automatic'
        self.assertEqual(self.call('POST', endpoint, {'plan_id': 'elsewhere-plan'})[0], 409)
        self.assertEqual(self.call('POST', '/api/mdcngi/organize/plan', self.plan())[0], 200)
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)
        self.stop_gateway()
        self.start_gateway()
        self.assertEqual(self.call('POST', endpoint, {'plan_id': 'plan-123'})[0], 200)
        self.assertEqual(self.call('POST', endpoint, {'plan_id': 'plan-123', 'source': '/etc'})[0], 422)
        self.assertEqual([request[1] for request in self.upstream.requests],
                         ['/api/mdcngi/organize/plan', endpoint])

    def test_mismatched_upstream_source_or_receipt_cannot_approve_plan(self):
        for override in [{'source': '/CloudNAS/staging/other.mp4'},
                         {'automatic_metadata': {'receipt_id': 'unrelated-receipt'}}]:
            self.upstream.plan_override = override
            self.assertEqual(self.call('POST', '/api/mdcngi/organize/plan', self.plan())[0], 502)
            self.assertFalse(self.journal.exists())
            self.assertEqual(self.call('POST', '/api/mdcngi/jobs/automatic', {'plan_id': 'plan-123'})[0], 409)

    def test_get_body_is_rejected_even_when_json_null(self):
        self.assertEqual(self.call('GET', '/api/config/common', raw=b'null')[0], 400)
        self.assertEqual(self.upstream.requests, [])

    def test_only_bounded_queue_pagination_query_is_allowed(self):
        path='/api/mdcngi/jobs?page=1&page_size=200'
        self.assertEqual(self.call('GET',path)[0],200)
        self.assertEqual(self.upstream.requests[-1][1],path)
        for query in ['page=0&page_size=200','page=1&page_size=201','page=1&page_size=20&page=2',
                      'page=1&page_size=20&cancel=true','page=1','page=1&page_size=-1']:
            self.assertEqual(self.call('GET','/api/mdcngi/jobs?'+query)[0],404)
        self.assertEqual(len(self.upstream.requests),1)

    def test_duplicate_json_and_oversized_body_do_not_reach_upstream(self):
        self.assertEqual(self.call('POST', '/api/mdcngi/media/probe',
                                   raw=b'{"source":"/CloudNAS/staging/a.mp4","source":"/etc/a.mp4"}')[0], 400)
        connection = http.client.HTTPConnection('127.0.0.1', self.gateway.server_port, timeout=3)
        try:
            connection.putrequest('POST', '/api/mdcngi/media/probe')
            connection.putheader('Authorization', 'Bearer ' + self.token)
            connection.putheader('Content-Type', 'application/json')
            connection.putheader('Content-Length', str(1024 * 1024 + 1))
            connection.endheaders()
            self.assertEqual(connection.getresponse().status, 413)
        finally:
            connection.close()
        self.assertEqual(self.upstream.requests, [])

    def test_world_readable_token_fails_startup(self):
        self.token_file.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'token_file_not_private'):
            GatewayServer(('127.0.0.1', 0), token_file=self.token_file,
                          staging_root='/CloudNAS/staging', state_file=self.journal)


if __name__ == '__main__':
    unittest.main()
