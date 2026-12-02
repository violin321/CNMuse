"""Replace verified published media while retaining its original files.

Authentication, metadata ownership, persisted plans, and worker serialization
belong to the publication service. This module only orchestrates the file steps
in that immutable plan. It never submits a link, deletes a file, or calls MDC.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath
import re

from app.cd2_client import CD2Client


class ReplacementPlanError(ValueError):
    """The saved swap plan is inconsistent; no remote operation is permitted."""


class ReplacementFileError(RuntimeError):
    """A file result is ambiguous; retained journal entries forbid replay."""

    def __init__(self, result):
        self.status = result.get('status', 'ambiguous')
        self.reason = result.get('reason', 'replacement_unconfirmed')
        super().__init__('换版结果待核查，原文件保留，请按本次发布记录核查')


def _required(result, *, count=None):
    if (not isinstance(result, dict) or not result.get('success')
            or count is not None and len(result.get('files') or []) != count):
        raise ReplacementFileError(result if isinstance(result, dict) else {})
    return result


def _path(raw):
    if (not isinstance(raw, str) or not raw.startswith('/') or len(raw.split('/')) < 4
            or any(ord(char) < 32 or ord(char) == 127 for char in raw)
            or any(char in raw for char in ('\\', '{', '}'))
            or any(part in ('', '.', '..') for part in raw.split('/')[1:])):
        raise ReplacementPlanError('换版发布路径无效，未操作文件')
    return PurePosixPath(raw)


def _token(token):
    if (not isinstance(token, dict) or type(token.get('size')) is not int or token['size'] < 0
            or not isinstance(token.get('hashes', []), list)
            or any(not isinstance(value, str) or not value for value in token.get('hashes', []))
            or not (token.get('hashes') or token.get('id'))):
        raise ReplacementPlanError('换版文件缺少可核验的标识，请重新生成发布计划')
    return token


def _manifest(cd2, publication_id, sources, old_files, targets, archive_root, prepare_root, reuse_originals=False):
    valid_id = (type(publication_id) is int and publication_id > 0) or (isinstance(publication_id, str)
               and re.fullmatch(r'(?:[a-f0-9]{32}|[a-f0-9]{64})', publication_id))
    if (not valid_id
            or not isinstance(sources, list) or not 1 <= len(sources) <= 100
            or not isinstance(old_files, list) or not 1 <= len(old_files) <= 50
            or not isinstance(targets, list) or len(sources) != len(targets)):
        raise ReplacementPlanError('换版发布计划参数无效')
    archive, prepare = _path(archive_root), _path(prepare_root)
    old_paths = [_path(item.get('path')) for item in old_files if isinstance(item, dict)]
    source_paths = [_path(item.get('path')) for item in sources if isinstance(item, dict)]
    target_paths = [_path(path) for path in targets]
    if len(old_paths) != len(old_files) or len(source_paths) != len(sources):
        raise ReplacementPlanError('换版文件清单无效')
    for item in sources + old_files:
        _token(item.get('token'))
    target_folder = old_paths[0].parent
    if (any(path.parent != target_folder for path in old_paths + target_paths)
            or len(set(old_paths)) != len(old_paths) or len(set(target_paths)) != len(target_paths)
            or (not reuse_originals and set(source_paths).intersection(old_paths + target_paths))
            or archive == prepare or archive in prepare.parents or prepare in archive.parents):
        raise ReplacementPlanError('换版目录或文件存在重叠，请重新生成发布计划')
    if reuse_originals:
        originals = {item['path']: item['token'] for item in old_files}
        reused = [item for item in sources if item['path'] in originals]
        if (type(reuse_originals) is not bool or len({item['path'] for item in sources}) != len(sources)
                or len(reused) != len(originals)
                or len(reused) >= len(sources)
                or {item['path'] for item in reused} != set(originals)
                or any(item['token'] != originals[item['path']] for item in reused)
                or set(source_paths).intersection(target_paths) - set(old_paths)):
            raise ReplacementPlanError('合并分段必须逐一保留全部已核验原片，未操作文件')
    for folder in (archive, prepare):
        CD2Client.validate_staging_template(str(folder), str(target_folder), require_code=False)
        CD2Client.validate_staging_template(str(folder), cd2.default_dest, require_code=False)
        for source in source_paths:
            if folder == source or folder in source.parents or source.parent in folder.parents:
                raise ReplacementPlanError('新资源与换版工作目录重叠，未操作文件')
    # Sources may include a verified original NFO in the library. It is copied
    # into a new slot and is never moved or overwritten. Resource ownership is
    # established by the publication service before this immutable plan exists.
    archived = [str(archive / path.name) for path in old_paths]
    if len(set(archived)) != len(archived):
        raise ReplacementPlanError('旧片归档文件名重复，未操作文件')
    result = {'publication_id': publication_id, 'sources': sources, 'old_files': old_files,
            'targets': targets, 'archive_root': str(archive), 'prepare_root': str(prepare),
            'archived_paths': archived, 'target_folder': str(target_folder)}
    if reuse_originals:
        result['reuse_originals'] = True
    return result


def _phase(journal, checkpoint, phase, **details):
    state = journal['replacement']
    state.update({'phase': phase, **details})
    checkpoint(journal)


def _same_token(actual, expected):
    if actual is None or actual.get('size') != expected.get('size'):
        return False
    hashes = expected.get('hashes') or []
    if hashes:
        return {value.strip().upper() for value in actual.get('hashes') or []} == {
            value.strip().upper() for value in hashes}
    return bool(expected.get('id') and actual.get('id') == expected['id'])


def replace_files(cd2, *, publication_id, sources, old_files, targets, archive_root,
                  prepare_root, journal, checkpoint, reuse_originals=False):
    """Copy all replacements, archive all old media, then install exact targets.

    ``sources`` and ``old_files`` are ``[{path, token}]``. ``targets`` correspond
    to sources in order. Tokens come from published_file_ops.inspect_files.
    ``checkpoint(journal)`` must commit synchronously, before the next RPC.
    Low-level operations journal each write before dispatch and never repeat an
    uncertain write. The returned recovery data identifies every preserved old
    file; this function does not restore files automatically after a failure.
    """
    from app import published_file_ops as ops

    manifest = _manifest(cd2, publication_id, sources, old_files, targets, archive_root, prepare_root, reuse_originals)
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if not isinstance(journal, dict) or not callable(checkpoint):
        raise ReplacementPlanError('换版发布记录不可持久化')
    state = journal.get('replacement')
    if state is not None and (not isinstance(state, dict) or state.get('manifest') != digest
                              or state.get('publication_id') != publication_id):
        raise ReplacementPlanError('换版发布记录与当前计划不一致，未操作文件')
    if state is None:
        journal['replacement'] = {'publication_id': publication_id, 'manifest': digest, 'phase': 'preflight'}
        checkpoint(journal)
    recovery = {'archive_root': manifest['archive_root'], 'old_files': [
        {'original': item['path'], 'preserved': archived, 'token': item['token']}
        for item, archived in zip(old_files, manifest['archived_paths'])],
        'new_targets': targets, 'prepare_root': manifest['prepare_root']}
    # Save the recovery map before the first filesystem write. NFO and posters
    # are never part of old_files, so they stay in their original directory.
    _phase(journal, checkpoint, journal['replacement']['phase'], recovery=recovery)
    try:
        # Once all copies are verified, original sources may have been archived
        # or their filenames reused by installation. The preparation journal
        # verifies each surviving copy or exact installed output on resume.
        prepared_state = (journal.get('file_ops') or {}).get('plans', {}).get('prepare') or {}
        if not (reuse_originals and prepared_state.get('state') == 'verified'):
            source_state = ops.inspect_files(cd2, [item['path'] for item in sources])
            if len(source_state) != len(sources) or any(not _same_token(actual, item['token'])
                    for actual, item in zip(source_state, sources)):
                raise ReplacementPlanError('新资源文件已变化，请重新生成发布计划')
        old_paths = {item['path'] for item in old_files}
        for target in targets:
            # Any occupied new path must be an original being archived, or an
            # installation owned and verified by this operation's journal.
            if target not in old_paths:
                ops.assert_install_target(cd2, publication_id=publication_id, target=target,
                                          journal=journal)
        _phase(journal, checkpoint, 'preparing')
        preparation_kwargs = {'allow_source_target_overlap': True} if reuse_originals else {}
        prepared = _required(ops.prepare_files(cd2, publication_id=publication_id, sources=sources, targets=targets,
                                     prepare_root=prepare_root, journal=journal, checkpoint=checkpoint,
                                     **preparation_kwargs), count=len(sources))
        _phase(journal, checkpoint, 'prepared')
        _required(ops.ensure_directory(cd2, archive_root, journal=journal, checkpoint=checkpoint))
        _phase(journal, checkpoint, 'archiving')
        archived = _required(ops.move_files(cd2, publication_id=publication_id, sources=old_files,
                                  targets=manifest['archived_paths'], journal=journal,
                                  checkpoint=checkpoint, operation='archive'), count=len(old_files))
        _phase(journal, checkpoint, 'archived')
        _phase(journal, checkpoint, 'installing')
        installed = _required(ops.install_files(cd2, publication_id=publication_id, prepared=prepared['files'],
                                     journal=journal, checkpoint=checkpoint), count=len(sources))
        _phase(journal, checkpoint, 'replaced')
        return {'success': True, 'status': 'replaced', 'files': installed['files'],
                'preserved_files': archived['files'], 'recovery': recovery,
                'metadata_preserved': True, 'requires_emby_confirmation': True}
    except Exception:
        # This is a recovery status, not permission to retry any RPC. Individual
        # file operations retain their own intent/verified/uncertain states.
        previous = journal['replacement'].get('phase', 'preflight')
        _phase(journal, checkpoint, 'needs_review', stopped_at=previous)
        raise
