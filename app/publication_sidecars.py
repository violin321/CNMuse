"""Publish verified local NFO/STRM sidecars without exposing stream URLs.

Plans contain paths and fingerprints only. All writes have durable intent,
exclusive temporary files, fsync and no-clobber installation. A replacement
archives obsolete STRMs before removing them; NFO and artwork are retained.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
from urllib.parse import quote, unquote, urlsplit, urlunsplit

_MAX_NFO = 2 * 1024 * 1024
_MAX_STRM = 16384
_ID = re.compile(r'(?:[a-f0-9]{32}|[a-f0-9]{64})\Z')
_HASH = re.compile(r'[a-f0-9]{64}\Z')


class SidecarError(RuntimeError):
    def __init__(self, reason, status='blocked'):
        self.reason, self.status = reason, status
        super().__init__(reason)


def _fail(reason):
    raise SidecarError(reason)


def _fingerprint(data):
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def _ident(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        _fail('invalid_publication')
    return value


def _absolute(value):
    if (not isinstance(value, str) or not value.startswith('/') or value == '/'
            or len(value) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or '\\' in value or any(p in {'', '.', '..'} for p in value.split('/')[1:])):
        _fail('invalid_sidecar_path')
    return PurePosixPath(value)


def _valid_token(token):
    if (not isinstance(token, dict) or type(token.get('size')) is not int or not 0 < token['size'] <= _MAX_NFO
            or not isinstance(token.get('sha256'), str) or not _HASH.fullmatch(token['sha256'])):
        _fail('invalid_sidecar_fingerprint')
    return token


def _roots():
    from app.database import DATA_DIR
    source = os.environ.get('CNMUSE_MDC_NFO_ROOT', '')
    output = os.environ.get('CNMUSE_PUBLICATION_OUTPUT_ROOT', '')
    data = os.environ.get('DATA_DIR') or DATA_DIR
    if not source or not output:
        _fail('publication_output_unconfigured')
    roots = [Path(str(_absolute(value))).resolve(strict=True) for value in (source, output, data)]
    if any(not path.is_dir() for path in roots):
        _fail('publication_root_unavailable')
    return roots


def _beneath(path, root, *, exists=False):
    path = Path(str(_absolute(str(path))))
    # Refuse symlinks, including within the mount, so unlink and hardlink never
    # operate on a different directory entry from the one reviewed.
    if not path.is_relative_to(root) or path == root:
        _fail('sidecar_outside_root')
    current = root
    for component in path.relative_to(root).parts:
        current = current / component
        if current.is_symlink():
            _fail('sidecar_symlink')
    resolved = path.resolve(strict=exists)
    if not resolved.is_relative_to(root):
        _fail('sidecar_outside_root')
    return resolved


def _read(path, root, *, limit=_MAX_NFO, missing=False):
    path = _beneath(path, root)
    try:
        with path.open('rb') as handle:
            data = handle.read(limit + 1)
    except FileNotFoundError:
        if missing:
            return None
        raise SidecarError('sidecar_source_missing') from None
    except OSError:
        raise SidecarError('sidecar_read_failed', 'retry') from None
    if not 0 < len(data) <= limit:
        _fail('sidecar_size_invalid')
    return data


def _check(path, root, token, *, missing=False, limit=_MAX_NFO):
    data = _read(path, root, missing=missing, limit=limit)
    if data is None:
        return None
    if _fingerprint(data) != _valid_token(token):
        _fail('sidecar_fingerprint_changed')
    return data


def _mapping(anchor):
    mappings = anchor.get('mappings')
    if not isinstance(mappings, list) or not mappings:
        _fail('sidecar_mapping_missing')
    drives, mounts = set(), set()
    for row in mappings:
        if not isinstance(row, dict):
            _fail('sidecar_mapping_invalid')
        host, cloud = _absolute(row.get('host')), _absolute(row.get('cloud'))
        suffix = cloud.parts[2:]
        if not suffix or host.parts[-len(suffix):] != suffix:
            _fail('sidecar_mapping_invalid')
        drives.add(str(PurePosixPath(*host.parts[:-len(suffix)])))
        mounts.add(cloud.parts[1])
    if len(drives) != 1 or len(mounts) != 1:
        _fail('sidecar_mapping_ambiguous')
    return {'host_drive': drives.pop(), 'cloud_mount': mounts.pop()}


def _host_path(mapping, cloud):
    cloud = _absolute(cloud)
    if cloud.parts[1] != mapping['cloud_mount'] or len(cloud.parts) < 4:
        _fail('sidecar_cross_mount')
    return str(PurePosixPath(mapping['host_drive'], *cloud.parts[2:]))


def _relative(host, prefix):
    try:
        relative = _absolute(host).relative_to(_absolute(prefix))
    except ValueError:
        _fail('sidecar_output_mapping_invalid')
    if len(relative.parts) < 2:
        _fail('sidecar_output_mapping_invalid')
    return relative.as_posix()


def _render(data, cloud, host, target_cloud, target_host):
    try:
        text = data.decode('utf-8-sig')
    except UnicodeError:
        _fail('strm_encoding_invalid')
    # A single conventional final newline is accepted, and kept exactly.
    ending = '\r\n' if text.endswith('\r\n') else '\n' if text.endswith('\n') else ''
    body = text[:-len(ending)] if ending else text
    if not body or body != body.strip() or any(ord(c) < 32 or ord(c) == 127 for c in body):
        _fail('strm_single_line_required')
    try:
        parsed = urlsplit(body)
    except ValueError:
        _fail('strm_invalid')
    if not parsed.scheme:
        if body != host:
            _fail('strm_source_mismatch')
        result = target_host
    else:
        if parsed.scheme.lower() not in {'http', 'https'} or not parsed.netloc:
            _fail('strm_scheme_invalid')
        try:
            decoded = unquote(parsed.path, errors='strict')
        except UnicodeError:
            _fail('strm_invalid')
        if not decoded.endswith(cloud):
            _fail('strm_source_mismatch')
        decoded_prefix = decoded[:-len(cloud)]
        boundary = None
        # Locate the encoded suffix without normalizing the rest of the URL.
        for index, char in enumerate(parsed.path):
            if char not in {'/', '%'}:
                continue
            if (unquote(parsed.path[index:]) == cloud
                    and unquote(parsed.path[:index]) == decoded_prefix):
                boundary = index
                break
        if boundary is None:
            _fail('strm_source_mismatch')
        new_suffix = quote(target_cloud, safe='/')
        result = urlunsplit((parsed.scheme, parsed.netloc, parsed.path[:boundary] + new_suffix,
                            parsed.query, parsed.fragment))
    # An unchanged original keeps its exact BOM/escaping/newline convention.
    if cloud == target_cloud and host == target_host:
        return data
    rendered = (result + ending).encode('utf-8')
    if len(rendered) > _MAX_STRM:
        _fail('strm_size_invalid')
    return rendered


def _proof_nfo(anchor, source_root):
    proof = anchor.get('proof') or {}
    settings = proof.get('settings') or []
    if len(settings) != 3 or Path(settings[1]).resolve(strict=True) != source_root:
        _fail('sidecar_roots_changed')
    records = proof.get('nfos')
    if not isinstance(records, dict) or not records:
        _fail('nfo_proof_missing')
    for host, record in records.items():
        if not isinstance(record, dict):
            _fail('nfo_proof_invalid')
        expected = source_root / str(PurePosixPath(_relative(host, settings[2])).with_suffix('.nfo'))
        if Path(record.get('path') or '') != expected:
            _fail('nfo_mapping_invalid')
        _check(expected, source_root, {key: record.get(key) for key in ('size', 'sha256')})
    return records, settings[2]


def _template(anchor, mapping, roots):
    source_root, output_root, data_root = roots
    records, prefix = _proof_nfo(anchor, source_root)
    override = anchor.get('template_override')
    if override is None:
        key, nfo = next(iter(records.items()))
        host = str(_absolute(key))
        candidates = [row['cloud'] for row in anchor['mappings'] if row['host'] == host]
        if len(set(candidates)) != 1:
            _fail('template_mapping_ambiguous')
        cloud = candidates[0]
        strm_path = Path(nfo['path']).with_suffix('.strm')
        strm = _read(strm_path, source_root, limit=_MAX_STRM)
        # Prove that the writable mount exposes the same existing NFO/STRM.
        for path, token in ((Path(nfo['path']), {key: nfo[key] for key in ('size', 'sha256')}),
                            (strm_path, _fingerprint(strm))):
            _check(output_root / path.relative_to(source_root), output_root, token)
        template = {'strm': str(strm_path), 'strm_root': str(source_root),
                    'strm_token': _fingerprint(strm), 'nfo': str(nfo['path']),
                    'nfo_token': {key: nfo[key] for key in ('size', 'sha256')},
                    'cloud': cloud, 'host': host}
    else:
        if not isinstance(override, dict):
            _fail('template_override_invalid')
        template = deepcopy(override)
        retained = data_root / 'publication-retained'
        strm_path = Path(template.get('strm') or '')
        relative = _beneath(strm_path, data_root, exists=True).relative_to(retained)
        if len(relative.parts) != 2 or not _ID.fullmatch(relative.parts[0]) or relative.name != 'template.strm':
            _fail('template_override_invalid')
        if template.get('strm_root') != str(data_root):
            _fail('template_override_invalid')
        nfo = next((value for value in records.values() if value['path'] == template.get('nfo')), None)
        if not nfo or template.get('nfo_token') != {key: nfo[key] for key in ('size', 'sha256')}:
            _fail('template_nfo_changed')
        _check(template['nfo'], source_root, template['nfo_token'])
        strm = _check(strm_path, data_root, template.get('strm_token'), limit=_MAX_STRM)
    if _host_path(mapping, template['cloud']) != template['host']:
        _fail('template_mapping_invalid')
    _render(strm, template['cloud'], template['host'], template['cloud'], template['host'])
    return template, prefix


def build_sidecars(anchor, video_targets, publication_id, kind):
    """Read-only plan; only paths, hashes and deterministic rules are returned."""
    try:
        ident = _ident(publication_id)
        if kind not in {'supplement', 'replace'} or not isinstance(anchor, dict):
            _fail('invalid_sidecar_plan')
        if not isinstance(video_targets, list) or not 1 <= len(video_targets) <= 50:
            _fail('invalid_sidecar_plan')
        targets = [str(_absolute(path)) for path in video_targets]
        originals = [str(_absolute(path)) for path in anchor.get('paths') or []]
        if (not originals or len({path.casefold() for path in targets}) != len(targets)
                or len({str(PurePosixPath(path).parent) for path in [*targets, *originals]}) != 1):
            _fail('invalid_sidecar_targets')
        roots = _roots()
        source_root, output_root, data_root = roots
        mapping = _mapping(anchor)
        template, prefix = _template(anchor, mapping, roots)
        strm_data = _check(template['strm'], Path(template['strm_root']), template['strm_token'], limit=_MAX_STRM)
        retained = data_root / 'publication-retained' / ident
        template_target = str(retained / 'template.strm')
        files, old_sidecars = [], []
        for target in targets:
            host = _host_path(mapping, target)
            relative = PurePosixPath(_relative(host, prefix))
            data = _render(strm_data, template['cloud'], template['host'], target, host)
            for suffix, token in (('.nfo', template['nfo_token']), ('.strm', _fingerprint(data))):
                relative_path = relative.with_suffix(suffix).as_posix()
                path = output_root / relative_path
                _beneath(path, output_root)
                if not path.parent.is_dir():
                    _fail('sidecar_target_directory_missing')
                existing = _read(path, output_root, missing=True)
                retained_file = existing is not None and _fingerprint(existing) == token
                # An existing exact unchanged original can be retained. New
                # filenames are never adopted merely for having equal content.
                original_sides = {PurePosixPath(_relative(_host_path(mapping, old), prefix)).with_suffix(suffix).as_posix()
                                  for old in originals}
                if suffix == '.nfo':
                    # A prior multipart replacement keeps the verified
                    # original NFO, even when that stem is no longer active.
                    original_sides.add(Path(template['nfo']).relative_to(source_root).as_posix())
                # Replacements retain NFO metadata. A later merge may reuse a
                # CD filename left by this movie's earlier publication, but
                # only its recorded exact path and fingerprint establish it.
                known_nfo = suffix == '.nfo' and any(
                    record.get('path') == str(path) and record.get('token') == token
                    for record in anchor.get('published_nfos') or [])
                action = 'retained' if retained_file and (relative_path in original_sides or known_nfo) else 'install'
                replacing_index = (kind == 'replace' and suffix == '.strm'
                                   and relative_path in original_sides)
                if existing is not None and action != 'retained' and not replacing_index:
                    _fail('sidecar_target_occupied')
                files.append({'path': str(path), 'relative': relative_path,
                              'kind': suffix[1:], 'cloud': target, 'host': host,
                              'token': token, 'action': action})
        target_strms = {item['path']: item for item in files if item['kind'] == 'strm'}
        if kind == 'replace':
            for index, old in enumerate(originals):
                host = _host_path(mapping, old)
                relative = str(PurePosixPath(_relative(host, prefix)).with_suffix('.strm'))
                path = output_root / relative
                expected = _render(strm_data, template['cloud'], template['host'], old, host)
                token = _fingerprint(expected)
                _check(path, output_root, token, limit=_MAX_STRM)
                if str(path) in target_strms and target_strms[str(path)]['token'] == token:
                    continue
                old_sidecars.append({'path': str(path), 'relative': relative, 'token': token,
                                     'archive': str(retained / f'old-{len(old_sidecars) + 1:03d}.strm')})
        reusable = {**template, 'strm': template_target, 'strm_root': str(data_root)}
        manifest = {'version': 1, 'publication_id': ident, 'kind': kind,
                    'source_root': str(source_root), 'output_root': str(output_root), 'data_root': str(data_root),
                    'target_prefix': prefix, 'mapping': mapping, 'template': template,
                    'files': files, 'old_sidecars': old_sidecars, 'reusable_template': reusable}
        validate_sidecars(manifest)
        return manifest
    except SidecarError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise SidecarError('sidecar_plan_unavailable') from None


def _state(manifest, journal):
    if not isinstance(manifest, dict) or manifest.get('version') != 1:
        _fail('invalid_sidecar_plan')
    _ident(manifest.get('publication_id'))
    if not isinstance(manifest.get('files'), list) or not 1 <= len(manifest['files']) <= 100:
        _fail('invalid_sidecar_plan')
    roots = _roots()
    if [manifest.get(key) for key in ('source_root', 'output_root', 'data_root')] != [str(root) for root in roots]:
        _fail('sidecar_roots_changed')
    saved = (journal or {}).get('sidecars') or {}
    if saved and (saved.get('publication_id') != manifest['publication_id'] or saved.get('manifest') != _digest(manifest)):
        _fail('sidecar_journal_changed')
    return roots, saved


def _owned(saved, key, path, token):
    operation = (saved.get('operations') or {}).get(key) or {}
    return (operation.get('state') in {'requested', 'verified'} and operation.get('path') == str(path)
            and operation.get('token') == token)


def _template_bytes(manifest, saved):
    template = manifest['template']
    roots = [Path(manifest[key]) for key in ('source_root', 'output_root', 'data_root')]
    backup = manifest['reusable_template']['strm']
    if _owned(saved, 'template', backup, template['strm_token']):
        data = _check(backup, roots[2], template['strm_token'], limit=_MAX_STRM)
    else:
        data = _check(template['strm'], Path(template['strm_root']), template['strm_token'], limit=_MAX_STRM)
    _check(template['nfo'], roots[0], template['nfo_token'])
    # Source and writable mount still have identical NFO contents.
    source_nfo = Path(template['nfo'])
    _check(roots[1] / source_nfo.relative_to(roots[0]), roots[1], template['nfo_token'])
    if template['strm_root'] == str(roots[0]):
        mirrored = roots[1] / Path(template['strm']).relative_to(roots[0])
        removal = next(((index, item) for index, item in enumerate(manifest.get('old_sidecars') or [])
                        if item['path'] == str(mirrored)), None)
        removed_by_us = bool(removal and _owned(saved, f'remove:{removal[0]}', mirrored, removal[1]['token']))
        if not removed_by_us:
            _check(mirrored, roots[1], template['strm_token'], limit=_MAX_STRM)
    return data


def _bytes_for(manifest, item, template_data):
    if item['kind'] == 'nfo':
        return _check(manifest['template']['nfo'], Path(manifest['source_root']), manifest['template']['nfo_token'])
    if item['kind'] != 'strm' or _host_path(manifest['mapping'], item['cloud']) != item['host']:
        _fail('sidecar_plan_changed')
    template = manifest['template']
    return _render(template_data, template['cloud'], template['host'], item['cloud'], item['host'])


def _installed_replacement(manifest, saved, old, actual):
    return actual is not None and any(
        item['path'] == old['path'] and item['action'] == 'install'
        and _fingerprint(actual) == item['token']
        and _owned(saved, f'file:{index}', item['path'], item['token'])
        for index, item in enumerate(manifest['files']))


def _writable_parent(path, root):
    """Read-only permission and mount checks; never probe by writing a file."""
    parent = _beneath(path, root).parent
    while not parent.exists() and parent != root:
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        _fail('sidecar_directory_not_writable')
    if os.statvfs(parent).f_flag & getattr(os, 'ST_RDONLY', 1):
        _fail('sidecar_mount_read_only')


def validate_sidecars(manifest, journal=None):
    """Read-only preflight; call before any cloud copy/archive operation."""
    try:
        roots, saved = _state(manifest, journal)
        source_root, output_root, data_root = roots
        template_data = _template_bytes(manifest, saved)
        ident = manifest['publication_id']
        retained = data_root / 'publication-retained' / ident
        expected_template = str(retained / 'template.strm')
        if manifest['reusable_template'] != {**manifest['template'], 'strm': expected_template, 'strm_root': str(data_root)}:
            _fail('sidecar_plan_changed')
        _beneath(expected_template, data_root)
        _writable_parent(expected_template, data_root)
        backup_data = _read(expected_template, data_root, missing=True, limit=_MAX_STRM)
        if backup_data is not None and (not _owned(saved, 'template', expected_template, manifest['template']['strm_token'])
                                        or _fingerprint(backup_data) != manifest['template']['strm_token']):
            _fail('template_target_occupied')
        seen = set()
        for index, item in enumerate(manifest['files']):
            if not isinstance(item, dict) or item.get('action') not in {'install', 'retained'}:
                _fail('invalid_sidecar_plan')
            relative = PurePosixPath(_relative(item['host'], manifest['target_prefix'])).with_suffix('.' + item['kind']).as_posix()
            if item.get('relative') != relative or item['path'] != str(output_root / relative):
                _fail('sidecar_plan_changed')
            path = _beneath(item['path'], output_root)
            _writable_parent(path, output_root)
            if str(path).casefold() in seen or not path.parent.is_dir():
                _fail('sidecar_target_directory_invalid')
            seen.add(str(path).casefold())
            rendered = _bytes_for(manifest, item, template_data)
            if _fingerprint(rendered) != _valid_token(item['token']):
                _fail('sidecar_plan_changed')
            actual = _read(path, output_root, missing=True)
            if item['action'] == 'retained':
                if actual is None or _fingerprint(actual) != item['token']:
                    _fail('retained_sidecar_changed')
            elif actual is not None:
                owned = (_owned(saved, f'file:{index}', path, item['token'])
                         and _fingerprint(actual) == item['token'])
                old_index = any(old['path'] == str(path) and old['token'] == _fingerprint(actual)
                                for old in manifest.get('old_sidecars') or [])
                if not owned and not old_index:
                    _fail('sidecar_target_occupied')
            elif actual is None and ((saved.get('operations') or {}).get(f'file:{index}') or {}).get('state') == 'verified':
                _fail('published_sidecar_missing')
        for index, item in enumerate(manifest.get('old_sidecars') or []):
            if manifest.get('kind') != 'replace':
                _fail('invalid_sidecar_plan')
            path = _beneath(item['path'], output_root)
            _writable_parent(path, output_root)
            if path.suffix != '.strm' or path == output_root or item.get('relative') != path.relative_to(output_root).as_posix():
                _fail('invalid_archive_plan')
            archive = _beneath(item['archive'], data_root)
            _writable_parent(archive, data_root)
            if archive != retained / f'old-{index + 1:03d}.strm':
                _fail('invalid_archive_plan')
            token = _valid_token(item['token'])
            actual = _read(path, output_root, missing=True, limit=_MAX_STRM)
            archived = _read(archive, data_root, missing=True, limit=_MAX_STRM)
            own_archive = _owned(saved, f'archive:{index}', archive, token)
            own_remove = _owned(saved, f'remove:{index}', path, token)
            if archived is not None and (not own_archive or _fingerprint(archived) != token):
                _fail('archive_target_occupied')
            if archived is None and ((saved.get('operations') or {}).get(f'archive:{index}') or {}).get('state') == 'verified':
                _fail('sidecar_archive_missing')
            if actual is None:
                if not own_remove or archived is None or _fingerprint(archived) != token:
                    _fail('old_sidecar_missing')
            elif _fingerprint(actual) != token:
                if not (own_remove and own_archive and archived is not None
                        and _installed_replacement(manifest, saved, item, actual)):
                    _fail('old_sidecar_changed')
        return None
    except SidecarError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise SidecarError('sidecar_preflight_failed') from None


def _save(journal, checkpoint, change):
    updated = deepcopy(journal)
    change(updated)
    try:
        checkpoint(deepcopy(updated))
    except Exception:
        raise SidecarError('checkpoint_failed') from None
    journal.clear()
    journal.update(updated)


def _record(journal, checkpoint, key, value):
    _save(journal, checkpoint, lambda state: state['sidecars']['operations'].update({key: value}))


def _fsync_dir(path):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _mkdir(path, root, journal, checkpoint):
    path = _beneath(path, root)
    if path.is_dir():
        return
    if path.exists():
        _fail('sidecar_directory_occupied')
    if path.parent != root:
        _mkdir(path.parent, root, journal, checkpoint)
    key = 'mkdir:' + str(path)
    _record(journal, checkpoint, key, {'state': 'requested', 'path': str(path)})
    try:
        path.mkdir()
    except FileExistsError:
        if not path.is_dir() or path.is_symlink():
            _fail('sidecar_directory_occupied')
    _fsync_dir(path.parent)
    _record(journal, checkpoint, key, {'state': 'verified', 'path': str(path)})


def _write(path, root, data, token, key, journal, checkpoint):
    path = _beneath(path, root)
    existing = _read(path, root, missing=True)
    saved = journal['sidecars']
    if existing is not None:
        if not _owned(saved, key, path, token) or _fingerprint(existing) != token:
            _fail('sidecar_target_occupied')
        _record(journal, checkpoint, key, {'state': 'verified', 'path': str(path), 'token': token})
        return
    if ((saved.get('operations') or {}).get(key) or {}).get('state') == 'verified':
        _fail('published_sidecar_missing')
    _mkdir(path.parent, root, journal, checkpoint)
    _record(journal, checkpoint, key, {'state': 'requested', 'path': str(path), 'token': token})
    descriptor, temporary = tempfile.mkstemp(prefix='.cnmuse-sidecar-', dir=path.parent)
    try:
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            _fail('sidecar_target_occupied')
        _fsync_dir(path.parent)
    finally:
        os.unlink(temporary)
    _check(path, root, token)
    _record(journal, checkpoint, key, {'state': 'verified', 'path': str(path), 'token': token})


def publish_sidecars(manifest, journal, checkpoint):
    """Write only the preflighted sidecars; uncertain results need explicit resume."""
    try:
        if not isinstance(journal, dict) or not callable(checkpoint):
            _fail('invalid_sidecar_journal')
        validate_sidecars(manifest, journal)
        roots, saved = _state(manifest, journal)
        source_root, output_root, data_root = roots
        if not saved:
            _save(journal, checkpoint, lambda state: state.update({'sidecars': {
                'version': 1, 'publication_id': manifest['publication_id'], 'manifest': _digest(manifest),
                'phase': 'preparing', 'operations': {}}}))
        template_data = _template_bytes(manifest, journal['sidecars'])
        # Preserve the reusable template before any operation can remove it.
        _write(Path(manifest['reusable_template']['strm']), data_root, template_data,
               manifest['template']['strm_token'], 'template', journal, checkpoint)
        for index, item in enumerate(manifest.get('old_sidecars') or []):
            path, archive = Path(item['path']), Path(item['archive'])
            existing = _read(path, output_root, missing=True, limit=_MAX_STRM)
            if existing is None:
                if not _owned(journal['sidecars'], f'remove:{index}', path, item['token']):
                    _fail('old_sidecar_missing')
                _check(archive, data_root, item['token'], limit=_MAX_STRM)
                continue
            if _fingerprint(existing) != item['token']:
                if (_installed_replacement(manifest, journal['sidecars'], item, existing)
                        and _owned(journal['sidecars'], f'remove:{index}', path, item['token'])
                        and _owned(journal['sidecars'], f'archive:{index}', archive, item['token'])):
                    _check(archive, data_root, item['token'], limit=_MAX_STRM)
                    continue
                _fail('old_sidecar_changed')
            _write(archive, data_root, existing, item['token'], f'archive:{index}', journal, checkpoint)
            _check(path, output_root, item['token'], limit=_MAX_STRM)
            _record(journal, checkpoint, f'remove:{index}', {'state': 'requested', 'path': str(path), 'token': item['token']})
            _check(archive, data_root, item['token'], limit=_MAX_STRM)
            _check(path, output_root, item['token'], limit=_MAX_STRM)
            path.unlink()
            _fsync_dir(path.parent)
            _record(journal, checkpoint, f'remove:{index}', {'state': 'verified', 'path': str(path), 'token': item['token']})
        for index, item in enumerate(manifest['files']):
            if item['action'] == 'retained':
                _check(item['path'], output_root, item['token'])
                continue
            _write(Path(item['path']), output_root, _bytes_for(manifest, item, template_data),
                   item['token'], f'file:{index}', journal, checkpoint)
        _save(journal, checkpoint, lambda state: state['sidecars'].update({'phase': 'published'}))
        return {'success': True, 'sidecars_published': True}
    except SidecarError as exc:
        return {'success': False, 'status': exc.status, 'reason': exc.reason,
                'message': '本地索引文件结果待核查，未覆盖不匹配文件'}
    except (OSError, ValueError, TypeError, KeyError):
        return {'success': False, 'status': 'unknown', 'reason': 'sidecar_operation_interrupted',
                'message': '本地索引文件操作中断，请核查发布记录'}
