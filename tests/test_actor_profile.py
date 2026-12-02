"""Single-actor tracking must use this actor's own subscription window."""
import os
import tempfile
import unittest

from fastapi import HTTPException
from app import database as db
from app.api import actor_profile


class ActorProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'test.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("INSERT INTO actors (id,name,tag_url,is_subscribed,subscription_start_date,video_count) VALUES (1,'甲','https://example.test/tag/a',1,'2026-09-01',9)")
            conn.execute("INSERT INTO actors (id,name,tag_url,is_subscribed,subscription_start_date) VALUES (2,'乙','https://example.test/tag/b',1,'all')")
            for i, (published, download, mdc, emby, kind) in enumerate([
                ('2026-08-01', 'pending', 'none', 0, 'movie'),   # Other actor expects this, subject does not.
                ('2026-09-05', 'pending', 'none', 0, 'movie'),   # Subject pending.
                ('2026-09-06', 'success', 'success', 1, 'movie'), # Subject in Emby.
                ('', 'success', 'pending', 0, 'movie'),           # Unknown date remains visible.
                ('2026-09-10', 'pending', 'none', 0, 'collection'),
            ], 1):
                conn.execute("""INSERT INTO videos (id,code,title,detail_url,actor_name,publish_time,download_status,mdc_status,in_emby,media_type)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (i, f'tx{i}', f'片名{i}', f'https://example.test/video/tx{i}', '乙', published, download, mdc, emby, kind))
                conn.execute("INSERT INTO video_actors (video_id,actor_id,is_primary) VALUES (?,1,0)", (i,))
                conn.execute("INSERT INTO video_actors (video_id,actor_id,is_primary) VALUES (?,2,1)", (i,))
            conn.execute("UPDATE videos SET magnet='magnet:?xt=urn:btih:sample' WHERE code='tx2'")
            conn.execute("""INSERT INTO background_jobs (job_type,payload,status,dedupe_key,created_at,updated_at)
                VALUES ('backfill_actor','{}','failed','backfill_actor:甲','2026-09-01','2026-09-01')""")

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def profile(self, actor_id=1, scope='pending', stage='all', page=1, limit=12):
        return actor_profile(actor_id=actor_id, scope=scope, stage=stage, page=page, limit=limit)

    def test_subject_window_excludes_older_costar_movie_and_collection(self):
        result = self.profile()
        self.assertEqual(result['summary']['library_total'], 5)
        self.assertEqual(result['summary']['expected_total'], 3)
        self.assertEqual(result['summary']['pending_total'], 2)
        self.assertEqual(result['summary']['in_emby_total'], 1)
        self.assertEqual(result['summary']['unknown_date_total'], 1)
        self.assertEqual({video['code'] for video in result['videos']}, {'tx2', 'tx4'})
        self.assertEqual(result['stage_counts']['awaiting_transfer'], 1)
        self.assertEqual(result['stage_counts']['awaiting_file'], 1)
        self.assertEqual(result['jobs'][0]['status'], 'failed')

    def test_filters_and_pagination(self):
        self.assertEqual([v['code'] for v in self.profile(scope='in_emby')['videos']], ['tx3'])
        self.assertEqual([v['code'] for v in self.profile(stage='awaiting_file')['videos']], ['tx4'])
        self.assertEqual(self.profile(scope='all', limit=2, page=2)['total'], 5)
        self.assertEqual(len(self.profile(scope='all', limit=2, page=2)['videos']), 2)

    def test_missing_magnet_is_explicitly_attention_worthy(self):
        with db.get_db() as conn:
            conn.execute("UPDATE videos SET magnet='' WHERE code='tx2'")
        result = self.profile(stage='missing_magnet')
        self.assertEqual(result['summary']['pending_total'], 2)
        self.assertEqual(result['stage_counts']['missing_magnet'], 1)
        self.assertEqual([video['code'] for video in result['videos']], ['tx2'])

    def test_unsubscribed_and_missing_actor(self):
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET is_subscribed=0 WHERE id=1")
        self.assertEqual(self.profile()['summary']['expected_total'], 0)
        self.assertEqual(self.profile(scope='all')['total'], 5)
        with self.assertRaises(HTTPException) as raised:
            self.profile(actor_id=404)
        self.assertEqual(raised.exception.status_code, 404)
