"""Native queue contract tests, including actual pinned-version receipts."""
import copy
import json
from pathlib import Path
import unittest

import requests

from app.ngi_client import NGiClient, NGiError


FIXTURE = json.loads((Path(__file__).parent / 'fixtures/ngi_native_tx4_actual.json').read_text())


class Transport:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        expected_method, suffix, value, status = self.replies.pop(0)
        assert (method, url.endswith(suffix)) == (expected_method, True)
        if isinstance(value, Exception):
            raise value
        result = requests.Response()
        result.status_code = status
        result._content = json.dumps(value, ensure_ascii=False).encode()
        return result


class NGiClientTests(unittest.TestCase):
    def client(self, replies=()):
        return NGiClient('http://native-gateway:19219', 'fixture-token-' + 'x' * 32,
                         source_roots=['/stage/input'],
                         output_roots=['/stage/native-first/output', '/stage/native-first/metadata'],
                         expected_mode=1, session=Transport(replies))

    def test_actual_first_attempt_and_result_contract(self):
        client = self.client()
        client.validate_plan(FIXTURE['plan'], metadata=FIXTURE['metadata'])
        client.validate_job(FIXTURE['queued'], FIXTURE['plan'])
        client.validate_job(FIXTURE['succeeded'], FIXTURE['plan'])

    def test_actual_fetch_identity_and_https_source_are_bound(self):
        client = self.client([('POST', '/native/fetch', FIXTURE['metadata'], 200)])
        client.fetch_metadata('TX-4', 'https://madouqu.com/video/tx4/')
        call = client.session.calls[0]
        self.assertFalse(call[2]['allow_redirects'])
        self.assertTrue(call[2]['headers']['Authorization'].startswith('Bearer '))

    def test_wrong_detail_url_stops_before_network(self):
        client = self.client()
        with self.assertRaisesRegex(NGiError, 'detail_url_identity_mismatch'):
            client.fetch_metadata('TX4', 'https://madouqu.com/video/tx6115/')
        self.assertFalse(client.session.calls)

    def test_cross_work_redirect_in_metadata_is_rejected(self):
        metadata = copy.deepcopy(FIXTURE['metadata'])
        metadata['data']['review']['presentation']['extra_metadata']['website'] = 'https://madouqu.com/video/tx6115/'
        client = self.client([('POST', '/native/fetch', metadata, 200)])
        with self.assertRaisesRegex(NGiError, 'automatic_metadata_binding_invalid'):
            client.fetch_metadata('TX4', 'https://madouqu.com/video/tx4/')

    def test_source_cannot_escape_staging_root(self):
        for source in ['/stage/input/../watched/TX4.mp4', '/stage/input2/TX4.mp4', '/watched/TX4.mp4']:
            with self.subTest(source=source), self.assertRaises(NGiError):
                self.client().parse_filename(source)

    def test_plan_rejects_unapproved_action_and_destination(self):
        for key, value in [('video', '/watched/TX4.mp4'), ('mode', 2)]:
            plan = copy.deepcopy(FIXTURE['plan'])
            plan[key] = value
            with self.subTest(key=key), self.assertRaises(NGiError):
                self.client().validate_plan(plan)
        plan = copy.deepcopy(FIXTURE['plan'])
        plan['actions'].append({'kind': 'delete', 'target': plan['video']})
        with self.assertRaisesRegex(NGiError, 'native_plan_action_unapproved'):
            self.client().validate_plan(plan)

    def test_receipt_sha_and_native_rating_cannot_change(self):
        for field, value in [('sha256', 'a' * 64), ('nativeRating', {'raw': '10'})]:
            plan = copy.deepcopy(FIXTURE['plan'])
            plan['automatic_metadata'][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(NGiError, 'native_plan_metadata_mismatch'):
                self.client().validate_plan(plan, metadata=FIXTURE['metadata'])

    def test_short_filename_parse_failure_does_not_clear_attribute_markers(self):
        caps = {'kind': 'automatic_queue', 'version': 'organize-automatic-queue-api-v2',
                'persistent_queue': True, 'required_store_version': 2,
                'legacy_queue_accepts_automatic': False}
        client = self.client([('GET', '/queue-capabilities', caps, 200),
                              ('POST', '/filename/parse', {'message': 'unsupported'}, 422)])
        with self.assertRaises(NGiError) as error:
            client.prepare_plan('TX4', 'https://madouqu.com/video/tx4/',
                                FIXTURE['plan']['source'].replace('.mp4', '-C.mp4'))
        self.assertEqual(error.exception.code, 'short_filename_attributes_require_review')
        self.assertEqual(len(client.session.calls), 2)

    def test_plain_short_id_gets_real_probe_and_receipt_bound_plan(self):
        caps = {'kind': 'automatic_queue', 'version': 'organize-automatic-queue-api-v2',
                'persistent_queue': True, 'required_store_version': 2,
                'legacy_queue_accepts_automatic': False}
        source = FIXTURE['plan']['source']
        media = {'source': source, 'probe_id': 'probe-fixture', 'expires_in_seconds': 600,
                 'method': 'Real', 'requested_method': 'Real', 'resolution': '720p',
                 'width': 320, 'height': 180, 'warnings': []}
        plan = copy.deepcopy(FIXTURE['plan'])
        plan['media_probe'] = {k: v for k, v in media.items()
                               if k not in {'probe_id', 'expires_in_seconds'}}
        client = self.client([('GET', '/queue-capabilities', caps, 200),
                              ('POST', '/filename/parse', {'message': 'unsupported'}, 422),
                              ('POST', '/media/probe', media, 200),
                              ('POST', '/native/fetch', FIXTURE['metadata'], 200),
                              ('GET', '/naming/test-cases', [{'id': 'fixture'}], 200),
                              ('POST', '/organize/plan', plan, 200)])
        prepared = client.prepare_plan('TX4', 'https://madouqu.com/video/tx4/', source)
        self.assertEqual(prepared['file_attributes_origin'], 'conservative_short_filename')
        body = client.session.calls[-1][2]['json']
        self.assertEqual(body['media_probe_id'], 'probe-fixture')
        self.assertNotIn('filename_parse_id', body)
        self.assertTrue(body['copy_subtitles'])
        self.assertEqual(body['test_case']['derived_inputs']['resolution'], '720p')
        self.assertFalse(any(call[1].endswith('/jobs/automatic') for call in client.session.calls))

    def test_short_flag_and_part_ambiguity_stops_for_review(self):
        client = self.client()
        for name in ['[tx4] title-C.mp4', '[tx4] 流出.mp4', '[tx4] 中文字幕.mp4',
                     '[tx4] title-CD1.mp4', '[tx4] title part 2.mp4', '[tx4] 无码.mp4',
                     '[tx4] title-UC.mp4', '[tx4] 合集.mp4', '[tx4] [hkd4]/video.mp4']:
            with self.subTest(name=name), self.assertRaises(NGiError):
                client.short_file_attributes('/stage/input/' + name, 'TX4')
        self.assertEqual(client.short_file_attributes('/stage/input/[tx4] title.mp4', 'TX4')['part'], '')

    def test_two_digit_hkd_uses_confirmed_cn_uncensored_policy(self):
        attrs = self.client().short_file_attributes(
            '/stage/input/opaque-landing/Actor/[HKD16] title/video.mp4', 'hkd16')
        self.assertEqual(attrs, {'parser_category': 'cn', 'mosaic': 'uncensored',
                                 'has_subtitle': False, 'part': ''})

    def test_short_filename_auth_failure_is_never_bypassed(self):
        client = self.client([('GET', '/queue-capabilities', {
            'kind': 'automatic_queue', 'version': 'organize-automatic-queue-api-v2',
            'persistent_queue': True, 'required_store_version': 2,
            'legacy_queue_accepts_automatic': False}, 200),
            ('POST', '/filename/parse', {'message': 'denied'}, 401)])
        with self.assertRaises(NGiError) as error:
            client.prepare_plan('TX4', 'https://madouqu.com/video/tx4/', FIXTURE['plan']['source'])
        self.assertEqual(error.exception.status, 401)
        self.assertEqual(len(client.session.calls), 2)

    def test_uncertain_enqueue_never_replays_post(self):
        client = self.client([('POST', '/jobs/automatic', requests.Timeout(), 0)])
        with self.assertRaises(NGiError) as error:
            client.enqueue(FIXTURE['plan'])
        self.assertTrue(error.exception.uncertain)
        self.assertEqual(len(client.session.calls), 1)

    def test_unexpected_enqueue_response_is_uncertain(self):
        job = copy.deepcopy(FIXTURE['queued'])
        job['source'] = '/stage/input/other.mp4'
        client = self.client([('POST', '/jobs/automatic', job, 202)])
        with self.assertRaises(NGiError) as error:
            client.enqueue(FIXTURE['plan'])
        self.assertTrue(error.exception.uncertain)

    def test_restart_readback_finds_same_receipt_without_post(self):
        job = FIXTURE['succeeded']
        client = self.client([('GET', '/jobs?page=1&page_size=100', {'jobs': [{'id': job['id'], 'source': job['source']}]}, 200),
                              ('GET', '/jobs/' + job['id'], job, 200)])
        self.assertEqual(client.find_job(FIXTURE['plan'])['id'], job['id'])
        self.assertTrue(all(call[0] == 'GET' for call in client.session.calls))

    def test_duplicate_source_jobs_are_not_accepted(self):
        job = FIXTURE['succeeded']
        client = self.client([('GET', '/jobs?page=1&page_size=100', [job, job], 200),
                              ('GET', '/jobs/' + job['id'], job, 200),
                              ('GET', '/jobs/' + job['id'], job, 200)])
        with self.assertRaisesRegex(NGiError, 'native_duplicate_source_jobs'):
            client.find_job(FIXTURE['plan'])

    def test_incomplete_paginated_queue_is_not_a_negative_lookup(self):
        client = self.client([('GET', '/jobs?page=1&page_size=100',
                              {'items': [], 'page': 1, 'page_size': 20, 'total': 21}, 200)])
        with self.assertRaisesRegex(NGiError, 'native_job_list_incomplete'):
            client.find_job(FIXTURE['plan'])

    def test_full_paginated_queue_can_reconcile_a_native_job(self):
        job = FIXTURE['succeeded']
        listing = {'items': [job], 'page': 1, 'page_size': 200, 'total': 1, 'paused': False}
        client = self.client([('GET', '/jobs?page=1&page_size=100', listing, 200),
                              ('GET', '/jobs/' + job['id'], job, 200)])
        self.assertEqual(client.find_job(FIXTURE['plan'])['id'], job['id'])

    def test_job_on_second_page_is_reconciled_without_enqueue(self):
        job = FIXTURE['succeeded']
        first = [{'id': f'job-other-{i}', 'source': f'/stage/input/unrelated/{i}.mp4'}
                 for i in range(100)]
        client = self.client([
            ('GET', '/jobs?page=1&page_size=100',
             {'items': first, 'page': 1, 'page_size': 100, 'total': 101}, 200),
            ('GET', '/jobs?page=2&page_size=100',
             {'items': [job], 'page': 2, 'page_size': 100, 'total': 101}, 200),
            ('GET', '/jobs/' + job['id'], job, 200)])
        self.assertEqual(client.find_job(FIXTURE['plan'])['id'], job['id'])
        self.assertTrue(all(call[0] == 'GET' for call in client.session.calls))

    def test_queue_pagination_change_does_not_become_a_negative_lookup(self):
        first = [{'id': f'job-other-{i}', 'source': f'/stage/input/unrelated/{i}.mp4'}
                 for i in range(100)]
        client = self.client([
            ('GET', '/jobs?page=1&page_size=100',
             {'items': first, 'page': 1, 'page_size': 100, 'total': 101}, 200),
            ('GET', '/jobs?page=2&page_size=100',
             {'items': [], 'page': 2, 'page_size': 100, 'total': 100}, 200)])
        with self.assertRaisesRegex(NGiError, 'native_job_list_incomplete'):
            client.find_job(FIXTURE['plan'])

    def test_wrong_operation_or_filename_receipt_rejected(self):
        for mutate in [lambda j: j['result'].update(operation_id='run-other'),
                       lambda j: j.update(filename_parse={'source': j['source']}),
                       lambda j: j['result'].update(nfo_preview='<movie/>')]:
            job = copy.deepcopy(FIXTURE['succeeded'])
            mutate(job)
            with self.assertRaises(NGiError):
                self.client().validate_job(job, FIXTURE['plan'])

    def test_missing_images_or_changed_watermarks_rejected(self):
        for mutate in [lambda j: j['result']['assets'].pop(),
                       lambda j: j['result']['assets'][0].update(watermarks=['unauthorized']),
                       lambda j: j['result']['assets'][0].update(bytes=0)]:
            job = copy.deepcopy(FIXTURE['succeeded'])
            mutate(job)
            with self.assertRaises(NGiError):
                self.client().validate_job(job, FIXTURE['plan'])


if __name__ == '__main__':
    unittest.main()
