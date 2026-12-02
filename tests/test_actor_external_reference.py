"""External actor references are manually confirmed notes, not new scrape data."""
import os
import tempfile
import unittest

from fastapi import HTTPException

from app import database as db
from app.api import ActorExternalReferenceModel, actor_profile, list_actors, update_actor_external_reference


class ActorExternalReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, 'test.db')
        db.init_db()
        with db.get_db() as conn:
            conn.execute("""INSERT INTO actors
                (id, name, tag_url, video_count, is_subscribed, last_synced_at)
                VALUES (1, '甲', 'https://example.test/a', 10, 1, '2026-09-21'),
                       (2, '乙', 'https://example.test/b', 5, 1, '2026-09-20'),
                       (3, '丙', 'https://example.test/c', 2, 1, NULL)""")

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def save(self, url='', aliases=None, actor_id=1):
        return update_actor_external_reference(actor_id, ActorExternalReferenceModel(
            xchina_url=url, aliases=aliases or []))

    def test_saves_link_and_aliases_without_touching_counts(self):
        url = 'https://xchina.co/model/id-6027d8841d9cb.html'
        result = self.save(url, ['别名', ' 别名 ', '另一个'])
        self.assertEqual(result['xchina_aliases'], ['别名', '另一个'])
        actor = actor_profile(actor_id=1, scope='pending', stage='all', page=1, limit=12)['actor']
        self.assertEqual(actor['xchina_url'], url)
        self.assertEqual(actor['xchina_aliases'], ['别名', '另一个'])
        self.assertEqual(actor['video_count'], 10)
        self.assertEqual(actor['is_subscribed'], 1)
        self.save()
        self.assertEqual(actor_profile(actor_id=1, scope='pending', stage='all', page=1, limit=12)['actor']['xchina_aliases'], [])
        self.assertIsNone(actor_profile(actor_id=1, scope='pending', stage='all', page=1, limit=12)['actor']['xchina_url'])

    def test_rejects_other_urls_and_aliases_without_link(self):
        for url in ('http://xchina.co/model/id-123.html',
                    'https://xchina.co.evil.test/model/id-123.html',
                    'https://xchina.co/videos/model-123.html',
                    'https://xchina.co/model/id-123.html?next=x'):
            with self.subTest(url=url), self.assertRaises(HTTPException) as ctx:
                self.save(url)
            self.assertEqual(ctx.exception.status_code, 422)
        with self.assertRaises(HTTPException) as ctx:
            self.save(aliases=['别名'])
        self.assertEqual(ctx.exception.status_code, 422)
        with self.assertRaises(HTTPException) as ctx:
            self.save(actor_id=404)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_recent_subscriptions_order_by_last_sync(self):
        result = list_actors(q=None, subscribed_only=True, segment='all', sort='synced_desc', page=1, limit=3)
        self.assertEqual([actor['name'] for actor in result['actors']], ['甲', '乙', '丙'])


if __name__ == '__main__':
    unittest.main()
