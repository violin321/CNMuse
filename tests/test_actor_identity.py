"""Actor identity groups preserve source provenance and never schedule media work."""
import json
import os
import sqlite3
import tempfile
import unittest

from app import actor_identity as identity
from app import database as db


class ActorIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "identity.db")
        db.init_db()
        with db.get_db() as conn:
            for actor_id, name, subscribed, start in (
                (1, "梓怡", 0, None), (2, "梓怡学妹", 1, "2026-09-01"),
                (3, "另一名称", 1, "2026-08-01"), (4, "第四名称", 0, None),
            ):
                conn.execute(
                    "INSERT INTO actors(id,name,tag_url,video_count,is_subscribed,"
                    "subscription_start_date,history_next_page,history_pages_scanned,history_complete,"
                    "last_synced_at,last_reconciled_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (actor_id, name, f"https://example.test/tag/{actor_id}", actor_id * 10,
                     subscribed, start, actor_id + 1, actor_id, actor_id % 2,
                     f"sync-{actor_id}", f"reconcile-{actor_id}"),
                )
            # Exact compatibility ownership, normalized ownership, and overlap.
            for video_id, primary, actor_ids in (
                (1, "梓怡", (1,)), (2, "梓怡学妹", (2,)),
                (3, "梓怡", (1, 2)), (4, "另一名称", (3,)),
                (5, "无关演员", (2,)), (6, "第四名称", (4,)),
                (7, "梓怡学妹的朋友", ()),
            ):
                conn.execute("INSERT INTO videos(id,code,title,detail_url,actor_name) VALUES(?,?,?,?,?)",
                             (video_id, f"tx{video_id}", f"测试{video_id}",
                              f"https://example.test/video/{video_id}", primary))
                for actor_id in actor_ids:
                    conn.execute("INSERT INTO video_actors(video_id,actor_id) VALUES(?,?)", (video_id, actor_id))
            conn.execute("INSERT INTO background_jobs(job_type,payload,status,created_at,updated_at) "
                         "VALUES('backfill_actor','{}','queued','before','before')")

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.temp.cleanup()

    def merge(self, source=2, target=1):
        with db.get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan = identity.identity_preview(conn, source, target)
            return identity.merge_identity(conn, source, target, plan["review_revision"])

    def test_migration_is_idempotent_and_backfills_no_identity(self):
        db.init_db()
        db.init_db()
        with db.get_db() as conn:
            self.assertEqual([row[0] for row in conn.execute("SELECT canonical_actor_id FROM actors")], [None] * 4)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM actor_identity_events").fetchone()[0], 0)
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(actors)")}
            self.assertIn("idx_actors_canonical", indexes)

    def test_existing_minimal_identity_schema_migrates_without_row_changes(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TABLE actors(id INTEGER PRIMARY KEY,name TEXT,tag_url TEXT)")
        conn.execute("INSERT INTO actors VALUES(1,'保留来源','https://example.test/tag/a')")
        identity.init_schema(conn)
        identity.init_schema(conn)
        self.assertEqual(conn.execute("SELECT id,name,tag_url,canonical_actor_id FROM actors").fetchone(),
                         (1, "保留来源", "https://example.test/tag/a", None))
        conn.close()

    def test_resolve_and_group_video_ids_use_exact_names_and_relations(self):
        with db.get_db() as conn:
            self.assertEqual(identity.resolve_actor(conn, name="梓怡学妹")["id"], 2)
            self.assertEqual(identity.group_video_ids(conn, 2), [2, 3, 5])
            self.assertEqual(identity.group_video_ids(conn, 1), [1, 3])
            with self.assertRaises(LookupError):
                identity.resolve_actor(conn, 999)
            with self.assertRaises(ValueError):
                identity.resolve_actor(conn)
        self.merge()
        with db.get_db() as conn:
            self.assertEqual(identity.resolve_actor(conn, name="梓怡学妹")["id"], 1)
            self.assertEqual([row["id"] for row in identity.group_members(conn, 2)], [1, 2])
            self.assertEqual(identity.group_video_ids(conn, 2), [1, 2, 3, 5])

    def test_sql_expression_rejects_user_expressions(self):
        self.assertEqual(identity.root_id_sql(), "COALESCE(a.canonical_actor_id,a.id)")
        self.assertEqual(identity.root_id_sql("member"), "COALESCE(member.canonical_actor_id,member.id)")
        with self.assertRaises(ValueError):
            identity.root_id_sql("actors; DROP TABLE actors")

    def test_group_work_lookup_ignores_unrelated_library_rows(self):
        self.merge()
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET name='梓怡新标签' WHERE id=2")
            conn.executemany(
                "INSERT INTO videos(code,title,detail_url,actor_name) VALUES(?,?,?,?)",
                [(f'unrelated-{i}', '其他作品', f'https://example.test/other/{i}', '无关演员')
                 for i in range(10000)],
            )
            instructions = [0]
            def tick():
                instructions[0] += 100
                return int(instructions[0] > 10000)
            conn.set_progress_handler(tick, 100)
            try:
                self.assertEqual(identity.group_video_ids(conn, 2), [1, 2, 3, 5])
            finally:
                conn.set_progress_handler(None, 0)
            self.assertLess(instructions[0], 10000)

    def test_preview_has_overlap_subscription_and_source_evidence_without_writes(self):
        with db.get_db() as conn:
            before = conn.total_changes
            plan = identity.identity_preview(conn, 2, 1)
            self.assertEqual(plan["canonical_name"], "梓怡")
            self.assertEqual(plan["local_works"], {"source_total": 3, "target_total": 2,
                                                  "overlap_count": 1, "merged_total": 4})
            self.assertEqual(plan["subscription"]["subscription_start_date"], "2026-09-01")
            self.assertEqual(plan["source_sources"][0]["tag_url"], "https://example.test/tag/2")
            self.assertEqual(len(plan["review_revision"]), 64)
            self.assertEqual(conn.total_changes, before)

    def test_merge_preserves_source_links_progress_profiles_and_work_state(self):
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET xchina_url='https://xchina.test/actor/2' WHERE id=2")
            conn.execute("INSERT INTO actor_external_profiles(actor_id,source_url,profile_json) "
                         "VALUES(2,'https://xchina.test/actor/2','{\"name\":\"梓怡学妹\"}')")
            actors_before = [dict(row) for row in conn.execute("SELECT * FROM actors ORDER BY id")]
            videos_before = [dict(row) for row in conn.execute("SELECT * FROM videos ORDER BY id")]
            relations_before = [tuple(row) for row in conn.execute("SELECT * FROM video_actors ORDER BY video_id,actor_id")]
            jobs_before = [dict(row) for row in conn.execute("SELECT * FROM background_jobs ORDER BY id")]
            profiles_before = [dict(row) for row in conn.execute("SELECT * FROM actor_external_profiles")]
        result = self.merge()
        self.assertEqual(result["name"], "梓怡")
        self.assertEqual(result["aliases"], ["梓怡学妹"])
        self.assertEqual(result["local_video_count"], 4)
        with db.get_db() as conn:
            actors_after = [dict(row) for row in conn.execute("SELECT * FROM actors ORDER BY id")]
            for before, after in zip(actors_before, actors_after):
                for key in before.keys() - {"canonical_actor_id", "is_subscribed", "subscription_start_date"}:
                    self.assertEqual(after[key], before[key], key)
            self.assertEqual([dict(row) for row in conn.execute("SELECT * FROM videos ORDER BY id")], videos_before)
            self.assertEqual([tuple(row) for row in conn.execute("SELECT * FROM video_actors ORDER BY video_id,actor_id")], relations_before)
            self.assertEqual([dict(row) for row in conn.execute("SELECT * FROM background_jobs ORDER BY id")], jobs_before)
            self.assertEqual([dict(row) for row in conn.execute("SELECT * FROM actor_external_profiles")], profiles_before)
            event = dict(conn.execute("SELECT * FROM actor_identity_events").fetchone())
            self.assertEqual(event["event_type"], "merge")
            self.assertEqual(json.loads(event["before_json"])["source"]["name"], "梓怡学妹")
            self.assertEqual(json.loads(event["after_json"])["aliases"], ["梓怡学妹"])

    def test_merge_two_existing_groups_is_flat_and_keeps_chosen_target_name(self):
        self.merge(2, 1)
        self.merge(4, 3)
        result = self.merge(2, 4)  # Alias IDs resolve to their roots.
        self.assertEqual(result["id"], 3)
        self.assertEqual(result["name"], "另一名称")
        self.assertEqual(result["source_count"], 4)
        self.assertEqual(result["local_video_count"], 6)
        with db.get_db() as conn:
            self.assertEqual([tuple(row) for row in conn.execute("SELECT id,canonical_actor_id FROM actors ORDER BY id")],
                             [(1, 3), (2, 3), (3, None), (4, 3)])
            self.assertEqual({(row[0], row[1]) for row in conn.execute("SELECT is_subscribed,subscription_start_date FROM actors")},
                             {(1, "2026-08-01")})

    def test_subscription_policy_all_is_widest_and_unsubscribed_dates_do_not_apply(self):
        for start in (None, "", "all"):
            with self.subTest(start=start), db.get_db() as conn:
                conn.execute("UPDATE actors SET is_subscribed=1,subscription_start_date=? WHERE id=2", (start,))
                plan = identity.identity_preview(conn, 2, 1)
                self.assertEqual(plan["subscription"]["subscription_start_date"], "all")
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET is_subscribed=0,subscription_start_date='all' WHERE id=2")
            conn.execute("UPDATE actors SET is_subscribed=1,subscription_start_date='2026-10-01' WHERE id=1")
            self.assertEqual(identity.identity_preview(conn, 2, 1)["subscription"]["subscription_start_date"], "2026-10-01")

    def test_unsubscribed_merge_remains_unsubscribed(self):
        result = self.merge(4, 1)
        self.assertEqual(result["is_subscribed"], 0)
        self.assertIsNone(result["subscription_start_date"])

    def test_external_conflicts_are_explicit_and_profiles_are_retained(self):
        with db.get_db() as conn:
            conn.execute("UPDATE actors SET xchina_url='https://xchina.test/a/' WHERE id=1")
            conn.execute("UPDATE actors SET xchina_url='https://xchina.test/b/' WHERE id=2")
            plan = identity.identity_preview(conn, 2, 1)
            self.assertTrue(plan["external_profile_conflict"])
            self.assertEqual(len(plan["external_profile_conflicts"]), 2)
            conn.execute("UPDATE actors SET xchina_url='https://xchina.test/a' WHERE id=2")
            self.assertFalse(identity.identity_preview(conn, 2, 1)["external_profile_conflict"])

    def test_old_or_reverse_preview_cannot_be_applied(self):
        with db.get_db() as conn:
            plan = identity.identity_preview(conn, 2, 1)
            with self.assertRaises(ValueError):
                identity.merge_identity(conn, 1, 2, plan["review_revision"])
            conn.execute("UPDATE actors SET is_subscribed=1 WHERE id=1")
            with self.assertRaises(ValueError):
                identity.merge_identity(conn, 2, 1, plan["review_revision"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM actor_identity_events").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT canonical_actor_id FROM actors WHERE id=2").fetchone()[0], None)

    def test_new_local_membership_invalidates_preview(self):
        with db.get_db() as conn:
            plan = identity.identity_preview(conn, 2, 1)
            conn.execute("INSERT INTO video_actors(video_id,actor_id) VALUES(6,1)")
            with self.assertRaises(ValueError):
                identity.merge_identity(conn, 2, 1, plan["review_revision"])

    def test_sync_timestamps_and_paging_do_not_invalidate_unchanged_plan(self):
        with db.get_db() as conn:
            plan = identity.identity_preview(conn, 2, 1)
            conn.execute("UPDATE actors SET last_synced_at='new',history_next_page=99 WHERE id=2")
            result = identity.merge_identity(conn, 2, 1, plan["review_revision"])
            self.assertEqual(result["canonical_actor_id"], 1)
            self.assertEqual(result["identity_sources"][1]["history_next_page"], 99)

    def test_same_group_repeated_merge_and_missing_actor_do_not_write(self):
        self.merge()
        with db.get_db() as conn:
            with self.assertRaises(ValueError):
                identity.identity_preview(conn, 1, 2)
            with self.assertRaises(ValueError):
                identity.merge_identity(conn, 1, 2, "x" * 64)
            with self.assertRaises(LookupError):
                identity.identity_preview(conn, 999, 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM actor_identity_events").fetchone()[0], 1)

    def test_detach_retains_current_policy_and_provenance(self):
        self.merge()
        with db.get_db() as conn:
            before = identity.describe_actor(conn, 1)
            result = identity.detach_identity(conn, 2, before["identity_revision"])
            self.assertEqual(result["name"], "梓怡学妹")
            self.assertEqual(result["aliases"], [])
            self.assertEqual(result["is_subscribed"], 1)
            self.assertEqual(result["subscription_start_date"], "2026-09-01")
            self.assertEqual(result["history_next_page"], 3)
            self.assertEqual(identity.describe_actor(conn, 1)["source_count"], 1)
            self.assertEqual(identity.group_video_ids(conn, 2), [2, 3, 5])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM actor_identity_events").fetchone()[0], 2)

    def test_detach_rejects_root_and_stale_group_revision(self):
        self.merge()
        with db.get_db() as conn:
            before = identity.describe_actor(conn, 1)
            with self.assertRaises(ValueError):
                identity.detach_identity(conn, 1, before["identity_revision"])
            conn.execute("UPDATE actors SET subscription_start_date='all' WHERE id=1")
            with self.assertRaises(ValueError):
                identity.detach_identity(conn, 2, before["identity_revision"])
            self.assertEqual(identity.resolve_actor(conn, 2)["id"], 1)

    def test_database_rejects_self_missing_root_nested_group_and_root_delete(self):
        self.merge()
        with db.get_db() as conn:
            for statement in (
                "UPDATE actors SET canonical_actor_id=1 WHERE id=1",
                "UPDATE actors SET canonical_actor_id=999 WHERE id=3",
                "UPDATE actors SET canonical_actor_id=2 WHERE id=3",
                "UPDATE actors SET canonical_actor_id=3 WHERE id=1",
                "DELETE FROM actors WHERE id=1",
                "INSERT INTO actors(id,name,tag_url,canonical_actor_id) VALUES(9,'无效','url',2)",
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(statement)
            self.assertEqual(identity.resolve_actor(conn, 2)["id"], 1)

    def test_helper_does_not_commit_callers_transaction(self):
        with db.get_db() as conn:
            plan = identity.identity_preview(conn, 2, 1)
            identity.merge_identity(conn, 2, 1, plan["review_revision"])
            self.assertTrue(conn.in_transaction)
            conn.rollback()
        with db.get_db() as conn:
            self.assertEqual(identity.resolve_actor(conn, 2)["id"], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM actor_identity_events").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
