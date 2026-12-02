"""Publication-scoped CD2 file operations with durable write receipts.

The caller owns the publication plan and persists ``checkpoint(journal)``.
Every mutating RPC is preceded by a successful checkpoint.  Copies preserve
their sources, use isolated slots and Skip on conflict.  An uncertain request
is reconciled from a strong file token or remains pending; it is never replayed.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re


class FileOpsError(RuntimeError):
    def __init__(self, reason, status="ambiguous"):
        self.reason = reason
        self.status = status
        super().__init__(reason)


def _path(value):
    if (not isinstance(value, str) or not value.startswith("/") or value == "/"
            or value.endswith("/") or "//" in value or "\\" in value
            or any(char in value for char in ("\x00", "\n", "\r"))
            or any(part in {".", ".."} for part in value.split("/"))):
        raise FileOpsError("invalid_path")
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def _token(value):
    if not isinstance(value, dict) or type(value.get("size")) is not int or value["size"] < 0:
        raise FileOpsError("invalid_token")
    hashes = value.get("hashes") or []
    ident = value.get("id") or ""
    if (not isinstance(hashes, (list, tuple)) or len(hashes) > 32
            or any(not isinstance(item, str) or not item or len(item) > 512
                   or any(char in item for char in ("\x00", "\n", "\r")) for item in hashes)
            or not isinstance(ident, str) or len(ident) > 1000):
        raise FileOpsError("invalid_token")
    result = {"size": value["size"], "hashes": sorted(set(item.strip().upper() for item in hashes)), "id": ident}
    if not result["hashes"] and not result["id"]:
        raise FileOpsError("weak_file_token")
    return result


def _same(expected, actual, *, content=False):
    if actual is None or expected["size"] != actual["size"]:
        return False
    shared_hash = bool(set(expected["hashes"]) & set(actual["hashes"]))
    if content or expected["hashes"]:
        return shared_hash
    return shared_hash or bool(expected["id"] and expected["id"] == actual["id"])


def _listing(client, directory):
    from clouddrive.proto import CloudDrive_pb2
    try:
        items = []
        for reply in client.GetSubFiles(CloudDrive_pb2.ListSubFileRequest(path=directory, forceRefresh=True)):
            items.extend(reply.subFiles)
        return items
    except Exception as exc:
        if isinstance(exc, FileNotFoundError) or "NOT_FOUND" in str(exc):
            return None
        raise FileOpsError("inspection_failed", "retry") from None


def _read(client, file_path):
    parent, basename = file_path.rsplit("/", 1)
    items = _listing(client, parent or "/")
    found = [item for item in items or [] if item.name == basename]
    if len(found) > 1:
        raise FileOpsError("ambiguous_file")
    if not found:
        return None
    item = found[0]
    if item.fileType == 0:
        raise FileOpsError("file_is_directory")
    raw = {"size": int(item.size), "hashes": list(dict(getattr(item, "fileHashes", {}) or {}).values()),
           "id": str(getattr(item, "id", "") or "")}
    token = _token(raw)
    return {"path": file_path, **token}


def inspect_files(cd2_wrapper, exact_paths, *, allow_missing=False):
    """Read exact files as ``{path, size, hashes, id}`` tokens, in input order.

    With ``allow_missing=True`` a missing file is represented by ``None``.
    Directory and RPC errors remain errors.  A size alone is never a token.
    """
    if not isinstance(exact_paths, (list, tuple)) or len(exact_paths) > 200:
        raise FileOpsError("invalid_files")
    paths = [_path(path) for path in exact_paths]
    try:
        client = cd2_wrapper._get_grpc_client()
    except Exception:
        raise FileOpsError("connection_failed", "retry") from None
    result = [_read(client, path) for path in paths]
    if not allow_missing and any(item is None for item in result):
        raise FileOpsError("file_missing")
    return result


def inspect_file(cd2_wrapper, exact_path):
    return inspect_files(cd2_wrapper, [exact_path], allow_missing=True)[0]


def assert_install_target(cd2_wrapper, publication_id, target, journal):
    """Allow an absent target or the exact output of this publication only."""
    target = _path(target)
    saved = journal.get("file_ops") or {}
    if saved and saved.get("publication_id") != publication_id:
        raise FileOpsError("journal_changed")
    try:
        client = cd2_wrapper._get_grpc_client()
    except Exception:
        raise FileOpsError("connection_failed", "retry") from None
    actual = _read(client, target)
    if actual is None:
        return
    for operation in saved.get("operations", {}).values():
        if (operation.get("kind") == "install" and operation.get("target") == target
                and operation.get("state") in {"requested", "accepted", "verified"}
                and _read(client, operation["source"]) is None
                and _same(operation.get("output") or operation["input"], actual)):
            return
    raise FileOpsError("target_occupied")


class _Ops:
    def __init__(self, cd2, journal, checkpoint, publication_id=None):
        if not isinstance(journal, dict) or not callable(checkpoint):
            raise FileOpsError("invalid_journal")
        if publication_id is not None and not (type(publication_id) is int and publication_id > 0
                or isinstance(publication_id, str) and re.fullmatch(r"[a-f0-9]{32}(?:[a-f0-9]{32})?", publication_id)):
            raise FileOpsError("invalid_publication")
        self.cd2, self.journal, self.checkpoint = cd2, journal, checkpoint
        try:
            self.client = cd2._get_grpc_client()
        except Exception:
            raise FileOpsError("connection_failed", "retry") from None
        saved = journal.get("file_ops") or {}
        if saved and (saved.get("version") != 1 or publication_id is not None
                      and saved.get("publication_id") != publication_id):
            raise FileOpsError("journal_changed")
        if not saved:
            self.save(lambda state: state.update({"file_ops": {"version": 1,
                "publication_id": publication_id, "plans": {}, "operations": {}}}))
        elif publication_id is not None and saved.get("publication_id") is None:
            raise FileOpsError("journal_changed")

    def save(self, change):
        updated = deepcopy(self.journal)
        change(updated)
        try:
            self.checkpoint(deepcopy(updated))
        except Exception:
            raise FileOpsError("checkpoint_failed", "blocked") from None
        self.journal.clear()
        self.journal.update(updated)

    def bind(self, name, plan):
        signature = _digest(plan)
        existing = self.journal["file_ops"]["plans"].get(name)
        if existing and existing["signature"] != signature:
            raise FileOpsError("plan_changed")
        if not existing:
            self.save(lambda state: state["file_ops"]["plans"].update({name: {"signature": signature}}))
        return self.journal["file_ops"]["plans"][name]

    def op(self, kind, source, target):
        key = _digest([kind, source, target])
        return key, self.journal["file_ops"]["operations"].get(key)

    def record(self, key, value):
        self.save(lambda state: state["file_ops"]["operations"].update({key: value}))

    def mkdir(self, directory):
        from clouddrive.proto import CloudDrive_pb2
        directory = _path(directory)
        if _listing(self.client, directory) is not None:
            return
        parent, basename = directory.rsplit("/", 1)
        if parent in {"", "/"}:
            raise FileOpsError("mount_missing")
        self.mkdir(parent)
        key, operation = self.op("mkdir", "", directory)
        if operation:
            raise FileOpsError("directory_creation_unconfirmed", "unknown")
        self.record(key, {"kind": "mkdir", "target": directory, "state": "requested"})
        try:
            self.client.CreateFolder(CloudDrive_pb2.CreateFolderRequest(parentPath=parent, folderName=basename))
        except Exception:
            raise FileOpsError("directory_creation_unconfirmed", "unknown") from None
        if _listing(self.client, directory) is None:
            raise FileOpsError("directory_creation_unconfirmed", "waiting")
        self.record(key, {"kind": "mkdir", "target": directory, "state": "verified"})

    def copy(self, source, expected, target):
        from clouddrive.proto import CloudDrive_pb2
        key, operation = self.op("copy", source, target)
        actual_source, actual_target = _read(self.client, source), _read(self.client, target)
        if not _same(expected, actual_source):
            raise FileOpsError("source_changed")
        if operation and operation.get("input") != expected:
            raise FileOpsError("journal_changed")
        if operation and operation.get("state") == "verified":
            if not _same(operation["output"], actual_target):
                raise FileOpsError("prepared_file_changed")
            return actual_target
        if actual_target is not None:
            receipt = bool(operation and operation.get("state") == "accepted" and operation.get("exact_result"))
            if not operation or not (_same(expected, actual_target, content=True)
                                     or receipt and actual_target["id"]):
                raise FileOpsError("copy_result_unconfirmed", "unknown" if operation else "ambiguous")
            output = _token(actual_target)
            self.record(key, {**operation, "state": "verified", "output": output})
            return actual_target
        if operation:
            raise FileOpsError("copy_result_unconfirmed", "unknown")
        operation = {"kind": "copy", "source": source, "target": target,
                     "input": expected, "state": "requested"}
        self.record(key, operation)
        try:
            result = self.client.CopyFile(CloudDrive_pb2.CopyFileRequest(
                theFilePaths=[source], destPath=target.rsplit("/", 1)[0],
                conflictPolicy=CloudDrive_pb2.ConflictPolicy_Skip))
        except Exception:
            raise FileOpsError("copy_result_unconfirmed", "unknown") from None
        if not getattr(result, "success", False):
            self.record(key, {**operation, "state": "rejected"})
            raise FileOpsError("copy_rejected")
        paths = list(getattr(result, "resultFilePaths", []) or [])
        self.record(key, {**operation, "state": "accepted", "exact_result": target in paths})
        return self.copy(source, expected, target)

    def preflight_move(self, kind, source, expected, target):
        _key, operation = self.op(kind, source, target)
        if operation and operation.get("input") != expected:
            raise FileOpsError("journal_changed")
        actual_source, actual_target = _read(self.client, source), _read(self.client, target)
        if actual_target is not None:
            reused = False
            if kind == "archive" and operation and operation.get("state") == "verified" and actual_source is not None:
                reused = any(action.get("kind") == "install" and action.get("target") == source
                    and action.get("state") in {"requested", "accepted", "verified"}
                    and _same(action.get("output") or action["input"], actual_source)
                    and _read(self.client, action["source"]) is None
                    for action in self.journal["file_ops"]["operations"].values())
            if operation and (actual_source is None or reused) and _same(expected, actual_target):
                return
            raise FileOpsError("target_occupied")
        if actual_source is None:
            raise FileOpsError("move_result_unconfirmed" if operation else "source_missing", "unknown" if operation else "ambiguous")
        if not _same(expected, actual_source):
            raise FileOpsError("source_changed")
        if operation:
            # A queued cloud operation can still happen later.  An unchanged
            # source does not authorize replaying its uncertain move request.
            raise FileOpsError("move_result_unconfirmed", "unknown")
        if _listing(self.client, target.rsplit("/", 1)[0]) is None:
            raise FileOpsError("target_directory_missing")

    def move(self, kind, source, expected, target, *, rename=False):
        from clouddrive.proto import CloudDrive_pb2
        if source == target:
            actual = _read(self.client, source)
            if not _same(expected, actual):
                raise FileOpsError("source_changed")
            return actual
        self.preflight_move(kind, source, expected, target)
        key, operation = self.op(kind, source, target)
        actual_target = _read(self.client, target)
        if actual_target is not None:
            self.record(key, {**operation, "state": "verified", "output": _token(actual_target)})
            return actual_target
        operation = {"kind": kind, "source": source, "target": target,
                     "input": expected, "state": "requested"}
        self.record(key, operation)
        try:
            if rename:
                result = self.client.RenameFile(CloudDrive_pb2.RenameFileRequest(
                    theFilePath=source, newName=target.rsplit("/", 1)[-1]))
            else:
                result = self.client.MoveFile(CloudDrive_pb2.MoveFileRequest(
                    theFilePaths=[source], destPath=target.rsplit("/", 1)[0],
                    conflictPolicy=CloudDrive_pb2.ConflictPolicy_Skip))
        except Exception:
            raise FileOpsError("move_result_unconfirmed", "unknown") from None
        if not getattr(result, "success", False):
            raise FileOpsError("move_result_unconfirmed", "unknown")
        self.record(key, {**operation, "state": "accepted"})
        actual_source, actual_target = _read(self.client, source), _read(self.client, target)
        if actual_source is not None or not _same(expected, actual_target):
            raise FileOpsError("move_result_unconfirmed", "unknown")
        self.record(key, {**operation, "state": "verified", "output": _token(actual_target)})
        return actual_target


def _failure(exc):
    return {"success": False, "status": exc.status, "reason": exc.reason,
            "message": "文件操作结果待核查，未重复提交" if exc.status in {"unknown", "waiting"}
            else "文件或发布计划已变化，未覆盖现有文件"}


def _sources(sources, targets, *, allow_source_target_overlap=False):
    if (not isinstance(sources, list) or not isinstance(targets, list)
            or not 1 <= len(sources) <= 100 or len(sources) != len(targets)):
        raise FileOpsError("invalid_files")
    normalized = []
    for source, target in zip(sources, targets):
        if not isinstance(source, dict):
            raise FileOpsError("invalid_files")
        path, destination = _path(source.get("path")), _path(target)
        token = _token(source.get("token"))
        if source["token"].get("path", path) != path:
            raise FileOpsError("token_path_mismatch")
        if path.split("/")[1] != destination.split("/")[1]:
            raise FileOpsError("cross_mount_operation")
        normalized.append({"path": path, "token": token, "target": destination})
    if len({item["target"] for item in normalized}) != len(normalized):
        raise FileOpsError("duplicate_target")
    if not allow_source_target_overlap and any(item["target"] in {source["path"] for source in normalized} for item in normalized):
        raise FileOpsError("source_target_overlap")
    return normalized


def ensure_directory(cd2_wrapper, directory, journal, checkpoint):
    try:
        _Ops(cd2_wrapper, journal, checkpoint).mkdir(directory)
        return {"success": True, "directory": directory}
    except FileOpsError as exc:
        return _failure(exc)


def prepare_files(cd2_wrapper, *, publication_id, sources, targets, prepare_root, journal, checkpoint,
                  allow_source_target_overlap=False):
    """Copy all files into separate slots; no final directory is changed."""
    try:
        root = _path(prepare_root)
        normalized = _sources(sources, targets, allow_source_target_overlap=allow_source_target_overlap)
        target_parents = {item["target"].rsplit("/", 1)[0] for item in normalized}
        if len(target_parents) != 1:
            raise FileOpsError("multiple_target_directories")
        cd2_wrapper.validate_staging_template(root, next(iter(target_parents)), require_code=False)
        if any(item["path"] == root or item["path"].startswith(root + "/") for item in normalized):
            raise FileOpsError("source_preparation_overlap")
        ops = _Ops(cd2_wrapper, journal, checkpoint, publication_id)
        saved = ops.bind("prepare", {"root": root, "files": normalized})
        if saved.get("state") == "verified":
            for item in saved["files"]:
                actual = _read(ops.client, item["path"])
                if actual is not None:
                    if not _same(item["token"], actual):
                        raise FileOpsError("prepared_file_changed")
                    continue
                # Installation moves a prepared copy away.  The completed
                # prepare cache survives this only when the same publication
                # has a strongly verified output at its saved exact target.
                assert_install_target(cd2_wrapper, publication_id, item["target"], journal)
                installed = _read(ops.client, item["target"])
                if installed is None or not _same(item["token"], installed):
                    raise FileOpsError("prepared_file_missing")
            return {"success": True, "files": deepcopy(saved["files"]), "source_files_preserved": True}
        for item in normalized:
            if not _same(item["token"], _read(ops.client, item["path"])):
                raise FileOpsError("source_changed")
        ops.mkdir(root)
        prepared = []
        for index, item in enumerate(normalized):
            slot = root + f"/file-{index + 1:03d}-" + _digest([item["path"], item["target"]])[:16]
            ops.mkdir(slot)
            copied_path = slot + "/" + item["path"].rsplit("/", 1)[-1]
            prepared_path = slot + "/" + item["target"].rsplit("/", 1)[-1]
            copy_key, copy_op = ops.op("copy", item["path"], copied_path)
            rename_key, rename_op = ops.op("prepare_rename", copied_path, prepared_path)
            if prepared_path != copied_path and rename_op:
                if not copy_op or copy_op.get("state") != "verified":
                    raise FileOpsError("journal_changed")
                output = ops.move("prepare_rename", copied_path, copy_op["output"], prepared_path, rename=True)
            else:
                output = ops.copy(item["path"], item["token"], copied_path)
                if copied_path != prepared_path:
                    output = ops.move("prepare_rename", copied_path, _token(output), prepared_path, rename=True)
            prepared.append({"path": prepared_path, "target": item["target"], "token": output})
        ops.save(lambda state: state["file_ops"]["plans"]["prepare"].update({"state": "verified", "files": prepared}))
        return {"success": True, "files": deepcopy(prepared), "source_files_preserved": True}
    except ValueError:
        return _failure(FileOpsError("unsafe_preparation_directory"))
    except FileOpsError as exc:
        return _failure(exc)


def move_files(cd2_wrapper, *, publication_id, sources, targets, journal, checkpoint, operation="archive"):
    """Move exact verified files with Skip; uncertain requests are read back."""
    try:
        if operation not in {"archive", "install", "restore"}:
            raise FileOpsError("invalid_operation")
        normalized = _sources(sources, targets)
        ops = _Ops(cd2_wrapper, journal, checkpoint, publication_id)
        ops.bind(operation, normalized)
        for item in normalized:
            ops.preflight_move(operation, item["path"], item["token"], item["target"])
        files = []
        for item in normalized:
            token = ops.move(operation, item["path"], item["token"], item["target"])
            files.append({"path": item["target"], "token": token})
        return {"success": True, "files": files}
    except FileOpsError as exc:
        return _failure(exc)


def install_files(cd2_wrapper, *, publication_id, prepared, journal, checkpoint):
    """Install exactly the preparation already verified in this journal."""
    saved = (journal.get("file_ops") or {}).get("plans", {}).get("prepare") or {}
    if saved.get("state") != "verified" or saved.get("files") != prepared:
        return _failure(FileOpsError("preparation_not_verified"))
    return move_files(cd2_wrapper, publication_id=publication_id,
                      sources=[{"path": item["path"], "token": item["token"]} for item in prepared],
                      targets=[item["target"] for item in prepared], journal=journal,
                      checkpoint=checkpoint, operation="install")


def publish_files(cd2_wrapper, *, publication_id, sources, targets, prepare_root, journal, checkpoint):
    try:
        for target in targets:
            assert_install_target(cd2_wrapper, publication_id, target, journal)
    except FileOpsError as exc:
        return _failure(exc)
    prepared = prepare_files(cd2_wrapper, publication_id=publication_id, sources=sources, targets=targets,
                             prepare_root=prepare_root, journal=journal, checkpoint=checkpoint)
    if not prepared.get("success"):
        return prepared
    return install_files(cd2_wrapper, publication_id=publication_id, prepared=prepared["files"],
                         journal=journal, checkpoint=checkpoint)
