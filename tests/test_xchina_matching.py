"""Title similarity is a hint, never automatic identity or a library write."""
import unittest
from app.xchina_matching import (AUTO_CONFIRM_THRESHOLD, TitleIndex, normalized_title,
                                 title_fingerprint, version_key, explicit_codes)
from app.xchina_client import explicit_code


def video(id_, title, media_type='movie'):
    return dict(id=id_, code=f'tx{1000 + id_}', title=title, media_type=media_type, in_emby=False)


def candidates(external, local, **kwargs):
    return TitleIndex([video(1, local, **kwargs)], ('测试艺人', '小林')).candidates({'title': external, 'code': None})


class MatchingTests(unittest.TestCase):
    def test_normalization_aliases_code_resolution_and_punctuation(self):
        self.assertEqual(normalized_title('[TX-1001] 测试艺人 城市 图书馆之旅 1080P H264', ('测试艺人',)), '城市图书馆之旅')
        self.assertEqual(title_fingerprint('城市：图书馆之旅'), title_fingerprint('城市 图书馆之旅'))
        self.assertNotEqual(title_fingerprint('城市图书馆之旅'), title_fingerprint('城市图书馆之旅 续篇'))
        self.assertTrue(candidates('小林 城市图书馆之旅', '测试艺人 城市 图书馆之旅'))
        self.assertEqual(explicit_code('城市图书馆之旅 CD02 H265'), None)
        self.assertEqual(explicit_codes('城市图书馆之旅 CD02 H265'), set())

    def test_exact_containment_and_phrase_reordering_are_only_candidates(self):
        examples = [('城市图书馆之旅', '城市 图书馆之旅'),
                    ('冬日公园见面会 悠长的午后时光', '冬日公园见面会'),
                    ('街头偶遇老朋友 一起骑行秋日公园', '秋日公园一起骑行 街头偶遇老朋友')]
        for external, local in examples:
            with self.subTest(external=external):
                result = candidates(external, local)
                self.assertEqual(len(result), 1)
                self.assertTrue(result[0]['reasons'])
                self.assertNotIn('confirmed', result[0])

    def test_generic_or_actor_only_or_unrelated_titles_are_not_matches(self):
        for external, local in [('小林 最新视频', '测试艺人 最新视频'), ('日常自拍', '日常自拍'),
                                ('图书馆', '图书馆'), ('城市图书馆之旅', '山间清晨野外摄影')]:
            self.assertEqual(candidates(external, local), [])

    def test_source_code_is_ignored_for_title_matching(self):
        for external in ('TX9999 城市图书馆之旅', 'TX1001 TX1002 城市图书馆之旅'):
            result = candidates(external, '城市图书馆之旅')
            self.assertEqual(len(result), 1)
            self.assertGreaterEqual(result[0]['score'], AUTO_CONFIRM_THRESHOLD)

    def test_version_conflicts_are_excluded(self):
        for suffix in ('上集', '下集', '完整版', '精编', '花絮', '合集', '中字', 'CD01', '第十一集'):
            with self.subTest(suffix=suffix):
                self.assertEqual(candidates('城市图书馆之旅', '城市图书馆之旅 ' + suffix), [])
        self.assertEqual(candidates('城市图书馆之旅 CD01', '城市图书馆之旅 CD02'), [])
        self.assertEqual(candidates('城市图书馆之旅', '城市图书馆之旅', media_type='collection'), [])
        self.assertTrue(candidates('城市图书馆之旅 合集', '城市图书馆之旅 合辑')[0]['warnings'])
        self.assertEqual(version_key('城市图书馆之旅 第十二集'), version_key('城市图书馆之旅 part 12'))
        self.assertEqual(version_key('城市图书馆之旅 第十二集'), version_key('城市图书馆之旅 CD12'))

    def test_max_three_exclusions_and_stable_order(self):
        index = TitleIndex([video(n, '城市图书馆之旅') for n in range(1, 8)], ())
        work = {'title': '城市图书馆之旅', 'code': None}
        self.assertEqual([c['id'] for c in index.candidates(work)], [1, 2, 3])
        self.assertEqual([c['id'] for c in index.candidates(work, {1, 2})], [3, 4, 5])

    def test_incompatible_versions_do_not_crowd_out_real_candidate(self):
        videos = [video(n, '城市图书馆之旅 下集') for n in range(1, 50)] + [video(55, '城市图书馆之旅')]
        self.assertEqual([c['id'] for c in TitleIndex(videos, ()).candidates({'title':'城市图书馆之旅','code':None})], [55])
