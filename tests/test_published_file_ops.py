"""In-memory CD2 filesystem checks; no real file or network writes."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from app.cd2_client import CD2Client
from app import published_file_ops as ops


class FakeFS:
    def __init__(self):
        self.dirs = {"/", "/115", "/115/staging", "/115/staging/batch",
                     "/115/staging/batch/resource-a", "/115/staging/batch/resource-b",
                     "/115/library", "/115/library/movie"}
        self.files = {}
        self.calls = []
        self.faults = {}
        self.counts = {}
        self.committed = {}
        self.deferred = []
        self.DeleteFile = Mock(side_effect=AssertionError("never delete"))
        self.AddOfflineFiles = Mock(side_effect=AssertionError("never submit a link"))

    def file(self, path, *, size=200_000_000, hashes=("HASH-ALPHA-123456789",), ident=None):
        self.dirs.add(path.rsplit("/", 1)[0])
        self.files[path] = {"size": size, "hashes": tuple(hashes), "id": ident or "id:" + path}

    def GetSubFiles(self, request):
        if request.path not in self.dirs:
            raise FileNotFoundError(request.path)
        prefix = request.path.rstrip("/") + "/"
        items = []
        for path in self.dirs:
            if path.startswith(prefix) and "/" not in path[len(prefix):] and path != request.path:
                items.append(SimpleNamespace(name=path[len(prefix):], fileType=0, size=0, id="dir:" + path, fileHashes={}))
        for path, item in self.files.items():
            if path.startswith(prefix) and "/" not in path[len(prefix):]:
                items.append(SimpleNamespace(name=path[len(prefix):], fileType=1, size=item["size"],
                                             id=item["id"], fileHashes=dict(enumerate(item["hashes"]))))
        return [SimpleNamespace(subFiles=items)]

    def checkpoint(self, journal):
        self.committed = deepcopy(journal)

    def before(self, kind, source, target):
        # Every remote write must already have durable intent in this test's
        # committed journal. No in-memory-only operation authorizes an RPC.
        actions = (self.committed.get("file_ops") or {}).get("operations", {}).values()
        assert any(action.get("state") == "requested" and action.get("target") == target
                   and (kind == "mkdir" or action.get("source") == source)
                   for action in actions), (kind, source, target, self.committed)
        self.calls.append((kind, source, target))
        self.counts[kind] = self.counts.get(kind, 0) + 1
        fault = self.faults.get((kind, self.counts[kind]))
        if fault == "before":
            raise TimeoutError("private upstream detail must not escape")
        return fault

    def CreateFolder(self, request):
        target = request.parentPath.rstrip("/") + "/" + request.folderName
        fault = self.before("mkdir", "", target)
        self.dirs.add(target)
        if fault == "after":
            raise TimeoutError("created but response lost")
        return SimpleNamespace(success=True)

    def CopyFile(self, request):
        from clouddrive.proto import CloudDrive_pb2
        assert request.conflictPolicy == CloudDrive_pb2.ConflictPolicy_Skip
        source = request.theFilePaths[0]
        target = request.destPath + "/" + source.rsplit("/", 1)[-1]
        fault = self.before("copy", source, target)
        if target in self.files:
            return SimpleNamespace(success=False, resultFilePaths=[])
        if fault == "defer":
            self.deferred.append((source, target))
        else:
            item = deepcopy(self.files[source])
            item["id"] = "copy-id:" + target
            self.files[target] = item
        if fault == "after":
            raise TimeoutError("copied but response lost")
        return SimpleNamespace(success=True, resultFilePaths=[] if fault == "no-receipt" else [target])

    def RenameFile(self, request):
        source = request.theFilePath
        target = source.rsplit("/", 1)[0] + "/" + request.newName
        fault = self.before("rename", source, target)
        if target in self.files:
            return SimpleNamespace(success=False)
        self.files[target] = self.files.pop(source)
        if fault == "after":
            raise TimeoutError("renamed but response lost")
        return SimpleNamespace(success=True)

    def MoveFile(self, request):
        from clouddrive.proto import CloudDrive_pb2
        assert request.conflictPolicy == CloudDrive_pb2.ConflictPolicy_Skip
        source = request.theFilePaths[0]
        target = request.destPath + "/" + source.rsplit("/", 1)[-1]
        fault = self.before("move", source, target)
        if target in self.files:
            return SimpleNamespace(success=False)
        self.files[target] = self.files.pop(source)
        if fault == "after":
            raise TimeoutError("moved but response lost")
        return SimpleNamespace(success=True)


class Wrapper:
    default_dest = "/115/library/{code}"
    validate_staging_template = staticmethod(CD2Client.validate_staging_template)

    def __init__(self, fs):
        self.fs = fs

    def _get_grpc_client(self):
        return self.fs


class PublishedFileOpsTests(unittest.TestCase):
    def setUp(self):
        self.fs = FakeFS()
        self.cd2 = Wrapper(self.fs)
        self.pub = "a" * 32
        self.root = "/115/staging/batch/publication-" + self.pub
        self.a = "/115/staging/batch/resource-a/same.mp4"
        self.b = "/115/staging/batch/resource-b/same.mp4"
        self.fs.file(self.a, hashes=("HASH-A-123456789",))
        self.fs.file(self.b, size=300_000_000, hashes=("HASH-B-123456789",))
        self.original = deepcopy(self.fs.files)
        self.journal = {}
        self.targets = ["/115/library/movie/movie-cd1.mp4", "/115/library/movie/movie-cd2.mp4"]

    def sources(self, paths=None):
        paths = paths or [self.b, self.a]
        tokens = ops.inspect_files(self.cd2, paths)
        return [{"path": path, "token": token} for path, token in zip(paths, tokens)]

    def publish(self, **changes):
        arguments = {"publication_id": self.pub, "sources": self.sources(), "targets": self.targets,
                     "prepare_root": self.root, "journal": self.journal, "checkpoint": self.fs.checkpoint}
        arguments.update(changes)
        return ops.publish_files(self.cd2, **arguments)

    def assert_sources_preserved(self):
        for path, item in self.original.items():
            self.assertEqual(self.fs.files[path], item)
        self.fs.DeleteFile.assert_not_called()
        self.fs.AddOfflineFiles.assert_not_called()

    def test_same_names_from_different_links_keep_order_and_sources(self):
        result = self.publish()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.fs.files[self.targets[0]]["hashes"], ("HASH-B-123456789",))
        self.assertEqual(self.fs.files[self.targets[1]]["hashes"], ("HASH-A-123456789",))
        copies = [call for call in self.fs.calls if call[0] == "copy"]
        self.assertEqual(len(copies), 2)
        self.assertNotEqual(copies[0][2], copies[1][2])
        self.assert_sources_preserved()

    def test_any_extension_and_same_nfo_source_can_be_copied_for_each_part(self):
        nfo = "/115/library/movie/movie.nfo"
        self.fs.file(nfo, size=600, hashes=("NFO-HASH-123456789",))
        source = self.sources([nfo])[0]
        targets = ["/115/library/movie/movie-cd1.nfo", "/115/library/movie/movie-cd2.nfo"]
        result = self.publish(sources=[source, source], targets=targets)
        self.assertTrue(result["success"], result)
        self.assertTrue(all(self.fs.files[path]["size"] == 600 for path in targets))
        self.assertIn(nfo, self.fs.files)

    def test_copy_completed_before_timeout_is_reconciled_without_recopy(self):
        self.fs.faults[("copy", 2)] = "after"
        first = self.publish()
        self.assertFalse(first["success"])
        self.assertEqual(first["status"], "unknown")
        self.assertFalse(any(path in self.fs.files for path in self.targets))
        result = self.publish()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.fs.counts["copy"], 2)
        self.assert_sources_preserved()

    def test_uncertain_copy_without_output_is_never_replayed(self):
        self.fs.faults[("copy", 1)] = "before"
        self.assertEqual(self.publish()["status"], "unknown")
        self.assertEqual(self.publish()["status"], "unknown")
        self.assertEqual(self.fs.counts["copy"], 1)
        self.assertFalse(any(path in self.fs.files for path in self.targets))
        self.assert_sources_preserved()

    def test_async_copy_waits_for_readback_without_replay(self):
        self.fs.faults[("copy", 1)] = "defer"
        self.assertEqual(self.publish()["status"], "unknown")
        self.assertEqual(self.publish()["status"], "unknown")
        source, target = self.fs.deferred.pop()
        self.fs.files[target] = {**self.fs.files[source], "id": "deferred-copy-id"}
        self.assertTrue(self.publish()["success"])
        self.assertEqual(self.fs.counts["copy"], 2)

    def test_rename_completed_before_timeout_is_reconciled(self):
        self.fs.faults[("rename", 1)] = "after"
        self.assertEqual(self.publish()["status"], "unknown")
        self.assertTrue(self.publish()["success"])
        self.assertEqual(self.fs.counts["copy"], 2)
        self.assertEqual(self.fs.counts["rename"], 2)

    def test_partial_install_recovery_uses_journal_and_never_recopies(self):
        self.fs.faults[("move", 1)] = "after"
        self.assertEqual(self.publish()["status"], "unknown")
        self.assertIn(self.targets[0], self.fs.files)
        self.assertNotIn(self.targets[1], self.fs.files)
        self.assertTrue(self.publish()["success"])
        self.assertEqual(self.fs.counts["copy"], 2)
        self.assertEqual(self.fs.counts["move"], 2)
        self.assertTrue(self.publish()["success"])
        self.assertEqual(self.fs.counts["move"], 2)

    def test_existing_same_size_and_hash_target_is_not_adopted(self):
        self.fs.file(self.targets[0], size=300_000_000, hashes=("HASH-B-123456789",))
        result = self.publish()
        self.assertEqual(result["reason"], "target_occupied")
        self.assertEqual(self.fs.calls, [])
        self.assert_sources_preserved()

    def test_final_batch_is_preflighted_before_the_first_install_move(self):
        sources = self.sources()
        prepared = ops.prepare_files(self.cd2, publication_id=self.pub, sources=sources,
            targets=self.targets, prepare_root=self.root, journal=self.journal, checkpoint=self.fs.checkpoint)
        self.assertTrue(prepared["success"])
        self.fs.file(self.targets[1], size=5, hashes=("UNRELATED-HASH",))
        result = ops.install_files(self.cd2, publication_id=self.pub, prepared=prepared["files"],
                                  journal=self.journal, checkpoint=self.fs.checkpoint)
        self.assertEqual(result["reason"], "target_occupied")
        self.assertNotIn(self.targets[0], self.fs.files)
        self.assertNotIn("move", self.fs.counts)

    def test_changed_source_hash_with_same_id_and_size_is_rejected_before_writes(self):
        sources = self.sources()
        self.fs.files[self.a]["hashes"] = ("DIFFERENT-HASH-123456789",)
        result = self.publish(sources=sources)
        self.assertEqual(result["reason"], "source_changed")
        self.assertEqual(self.fs.calls, [])

    def test_checkpoint_failure_prevents_the_related_copy_rpc(self):
        def fail_copy(journal):
            actions = journal.get("file_ops", {}).get("operations", {}).values()
            if any(action.get("kind") == "copy" for action in actions):
                raise OSError("disk full")
            self.fs.checkpoint(journal)
        result = self.publish(checkpoint=fail_copy)
        self.assertEqual(result["reason"], "checkpoint_failed")
        self.assertNotIn("copy", self.fs.counts)
        self.assert_sources_preserved()

    def test_preparation_cache_is_rechecked_before_old_media_can_be_archived(self):
        kwargs = dict(publication_id=self.pub, sources=self.sources(), targets=self.targets,
                      prepare_root=self.root, journal=self.journal, checkpoint=self.fs.checkpoint)
        first = ops.prepare_files(self.cd2, **kwargs)
        self.assertTrue(first["success"])
        del self.fs.files[first["files"][1]["path"]]
        before = len(self.fs.calls)
        second = ops.prepare_files(self.cd2, **kwargs)
        self.assertEqual(second["reason"], "prepared_file_missing")
        self.assertEqual(len(self.fs.calls), before)

    def test_weak_token_and_cross_mount_and_traversal_are_rejected(self):
        self.fs.file("/115/staging/weak.nfo", size=10, hashes=(), ident="")
        self.fs.files["/115/staging/weak.nfo"]["id"] = ""
        with self.assertRaisesRegex(ops.FileOpsError, "weak_file_token"):
            ops.inspect_files(self.cd2, ["/115/staging/weak.nfo"])
        self.assertEqual(self.publish(targets=["/other/library/a.mp4", self.targets[1]])["reason"], "cross_mount_operation")
        self.assertEqual(self.publish(prepare_root="/115/staging/../library/prep")["reason"], "invalid_path")
        self.assertEqual(self.fs.calls, [])

    def test_id_only_copy_requires_exact_accepted_copy_receipt_and_new_id(self):
        self.fs.files[self.a]["hashes"] = ()
        self.fs.files[self.b]["hashes"] = ()
        self.assertTrue(self.publish()["success"])
        fs = FakeFS()
        fs.file(self.a, hashes=())
        fs.faults[("copy", 1)] = "no-receipt"
        cd2 = Wrapper(fs)
        source = {"path": self.a, "token": ops.inspect_file(cd2, self.a)}
        result = ops.publish_files(cd2, publication_id=self.pub, sources=[source], targets=[self.targets[0]],
            prepare_root=self.root, journal={}, checkpoint=fs.checkpoint)
        self.assertEqual(result["reason"], "copy_result_unconfirmed")
        self.assertNotIn(self.targets[0], fs.files)

    def test_read_missing_is_explicit_and_changed_plan_cannot_reuse_a_journal(self):
        self.assertIsNone(ops.inspect_file(self.cd2, "/115/library/movie/missing.nfo"))
        with self.assertRaisesRegex(ops.FileOpsError, "file_missing"):
            ops.inspect_files(self.cd2, [self.a, "/115/library/movie/missing.nfo"])
        self.fs.faults[("copy", 1)] = "before"
        self.publish()
        result = self.publish(sources=self.sources([self.a, self.b]))
        self.assertEqual(result["reason"], "plan_changed")
        self.assertEqual(self.fs.counts["copy"], 1)

    def test_archive_batch_is_preflighted_and_id_tokens_survive_move(self):
        old = ["/115/library/movie/old-cd1.mp4", "/115/library/movie/old-cd2.mp4"]
        for path in old:
            self.fs.file(path, hashes=())
        sources = self.sources(old)
        archive = "/115/staging/batch/archive-" + self.pub
        self.assertTrue(self.publish()["success"])
        self.assertTrue(ops.ensure_directory(self.cd2, archive, self.journal, self.fs.checkpoint)["success"])
        self.fs.files[old[1]]["id"] = "changed-id"
        before = self.fs.counts.get("move", 0)
        result = ops.move_files(self.cd2, publication_id=self.pub, sources=sources,
            targets=[archive + "/" + path.rsplit("/", 1)[-1] for path in old],
            journal=self.journal, checkpoint=self.fs.checkpoint)
        self.assertEqual(result["reason"], "source_changed")
        self.assertEqual(self.fs.counts.get("move", 0), before)
        self.assertIn(old[0], self.fs.files)

    def test_completed_swap_archive_remains_owned_after_new_file_occupies_old_name(self):
        old = self.targets[0]
        self.fs.file(old, hashes=("OLD-HASH-123456789",))
        source = self.sources([old])
        archive = "/115/staging/batch/archive-" + self.pub
        prepared = ops.prepare_files(self.cd2, publication_id=self.pub, sources=self.sources(),
            targets=self.targets, prepare_root=self.root, journal=self.journal, checkpoint=self.fs.checkpoint)
        self.assertTrue(prepared["success"])
        self.assertTrue(ops.ensure_directory(self.cd2, archive, self.journal, self.fs.checkpoint)["success"])
        targets = [archive + "/" + old.rsplit("/", 1)[-1]]
        kwargs = dict(publication_id=self.pub, sources=source, targets=targets,
                      journal=self.journal, checkpoint=self.fs.checkpoint)
        self.assertTrue(ops.move_files(self.cd2, **kwargs)["success"])
        self.assertTrue(ops.install_files(self.cd2, publication_id=self.pub, prepared=prepared["files"],
                                        journal=self.journal, checkpoint=self.fs.checkpoint)["success"])
        before = len(self.fs.calls)
        self.assertTrue(ops.move_files(self.cd2, **kwargs)["success"])
        self.assertEqual(len(self.fs.calls), before)
        self.assertEqual(self.fs.files[targets[0]]["hashes"], ("OLD-HASH-123456789",))
        self.assertEqual(self.fs.files[old]["hashes"], ("HASH-B-123456789",))


if __name__ == "__main__":
    unittest.main()
