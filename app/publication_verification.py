"""Exact, read-only evidence matching for a supplemental publication in Emby.

The caller owns path mapping (for example a CD2 movie to its local STRM).
This matcher never infers equivalence from a filename, movie code, or title.
"""
from __future__ import annotations

import re


def _exact_path(value):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > 4096 or any(char in value for char in ('\x00', '\r', '\n'))):
        return None
    # Preserve case and separators: only an exact caller-provided path can
    # establish ownership. Both absolute POSIX and Windows paths are allowed.
    if value.startswith('/'):
        parts = value.split('/')[1:]
    elif re.match(r'^[A-Za-z]:[\\/]', value):
        parts = re.split(r'[\\/]', value[3:])
    else:
        return None
    if not parts or any(part in {'', '.', '..'} for part in parts):
        return None
    return value


def match_publication_items(items, expected_paths):
    """Match every expected path to one unique Emby item/media source.

    Return ``verified``, ordered ``matches`` and explicit ``missing_paths`` /
    ``ambiguous_paths``. A match has ``path``, ``item_id`` and optional
    ``media_source_id``. Item.Path and MediaSources.Path describing the same
    item/file are one match; two distinct media source IDs or item IDs are
    ambiguous. Identical repeated response entries do not add evidence.
    """
    if not isinstance(expected_paths, list) or not 1 <= len(expected_paths) <= 50:
        raise ValueError('发布结果须包含 1–50 个精确媒体路径')
    expected = [_exact_path(path) for path in expected_paths]
    if any(path is None for path in expected):
        raise ValueError('发布结果媒体路径无效')
    if len({path.casefold() for path in expected}) != len(expected):
        raise ValueError('发布结果包含重复媒体路径')
    if not isinstance(items, list):
        raise ValueError('Emby 媒体列表无效')

    wanted = set(expected)
    candidates = {path: {} for path in expected}
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get('Id') or '').strip()
        if not item_id:
            continue
        by_path = {}
        sources = item.get('MediaSources')
        for source in sources if isinstance(sources, list) else []:
            if not isinstance(source, dict):
                continue
            path = _exact_path(source.get('Path'))
            if path not in wanted:
                continue
            source_id = str(source.get('Id') or '').strip() or None
            by_path.setdefault(path, set()).add(source_id)
        item_path = _exact_path(item.get('Path'))
        if item_path in wanted and item_path not in by_path:
            by_path[item_path] = {None}
        for path, source_ids in by_path.items():
            # A source without an ID is the same evidence as a unique source
            # with an ID, but cannot disambiguate several identified sources.
            if len(source_ids) > 1:
                source_ids.discard(None)
            for source_id in source_ids:
                candidates[path][(item_id, source_id)] = {
                    'path': path, 'item_id': item_id, 'media_source_id': source_id,
                }

    matches, missing, ambiguous = [], [], []
    for path in expected:
        found = list(candidates[path].values())
        # A duplicate item response may omit MediaSources in one copy. Merge
        # that item-only evidence with its one explicit media source.
        grouped = {}
        for match in found:
            grouped.setdefault(match['item_id'], []).append(match)
        found = []
        for values in grouped.values():
            identified = [match for match in values if match['media_source_id'] is not None]
            found.extend(identified or values)
        if not found:
            missing.append(path)
        elif len(found) != 1:
            ambiguous.append(path)
        else:
            matches.append(found[0])
    # Every logical Emby source must correspond to one expected file. An
    # external response reusing a source ID for distinct files cannot prove
    # that all files were imported independently.
    owners = {}
    for match in matches:
        if match['media_source_id'] is not None:
            key = (match['item_id'], match['media_source_id'])
            owners.setdefault(key, []).append(match['path'])
    reused = {path for paths in owners.values() if len(paths) > 1 for path in paths}
    if reused:
        ambiguous.extend(path for path in expected if path in reused and path not in ambiguous)
        matches = [match for match in matches if match['path'] not in reused]
    return {'verified': not missing and not ambiguous, 'matches': matches,
            'missing_paths': missing, 'ambiguous_paths': ambiguous}
