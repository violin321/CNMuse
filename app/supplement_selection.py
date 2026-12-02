"""Build immutable file selections from explicitly reviewed supplements.

This module performs no database access or file operations.  All paths and
sizes in the result come from the server's current batch/member/candidate
snapshot; browser-supplied paths are only lookup keys.
"""
from __future__ import annotations

import json
from collections.abc import Mapping


def _positive_id(value, label):
    if type(value) is not int or value <= 0:
        raise ValueError(label + '无效')
    return value


def _relative_path(value):
    if (not isinstance(value, str) or not value or len(value) > 1000
            or value != value.strip() or value.startswith(('/', '\\'))
            or any(char in value for char in ('\\', '\x00', '\r', '\n'))
            or any(part in {'', '.', '..'} for part in value.split('/'))):
        raise ValueError('候选路径必须位于当前补充资源暂存目录内')
    return value


def _absolute_folder(value):
    if (not isinstance(value, str) or not value.startswith('/')
            or value != value.strip() or len(value) > 4096
            or any(char in value for char in ('\\', '\x00', '\r', '\n'))):
        raise ValueError('补充资源暂存目录不可用，请重新核查')
    path = value.rstrip('/')
    if (not path or len(path.split('/')) < 3
            or any(part in {'', '.', '..'} for part in path.split('/')[1:])):
        raise ValueError('补充资源暂存目录不可用，请重新核查')
    return path


def _reviewed_paths(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ValueError('补充资源的已审核候选无效，请重新核查') from exc
    if not isinstance(value, list):
        raise ValueError('补充资源的已审核候选无效，请重新核查')
    paths = [_relative_path(path) for path in value]
    if len({path.casefold() for path in paths}) != len(paths):
        raise ValueError('补充资源的已审核候选存在重名，请重新核查')
    return set(paths)


def build_selection(batch, members, selected, mode, candidates_by_member):
    """Return an ordered, server-derived publication manifest.

    ``selected`` contains ``{member_id, path}`` references. ``members`` may be
    raw database rows converted to dicts (``selected_paths`` as JSON) or the
    decoded supplement snapshot.  ``candidates_by_member`` maps a member ID to
    its current physical candidate list.  A ``parts`` selection can span
    several members of this one reviewed batch and retains the supplied order.
    """
    if not isinstance(batch, Mapping) or batch.get('state') != 'reviewed':
        raise ValueError('请先完成本批补充内容审核，再确认发布')
    batch_id = _positive_id(batch.get('id'), '补充批次')
    root = _absolute_folder(batch.get('root'))
    if mode not in {'single', 'parts'}:
        raise ValueError('补充发布方式无效')
    if not isinstance(selected, list):
        raise ValueError('请选择已审核的补充视频')
    if ((mode == 'single' and len(selected) != 1)
            or (mode == 'parts' and not 2 <= len(selected) <= 50)):
        raise ValueError('单片发布须选择一个视频；连续分段须按顺序选择 2–50 个视频')
    if not isinstance(members, (list, tuple)) or not isinstance(candidates_by_member, Mapping):
        raise ValueError('补充资源候选快照无效，请重新核查')

    indexed = {}
    for member in members:
        if not isinstance(member, Mapping):
            raise ValueError('补充资源候选快照无效，请重新核查')
        member_id = _positive_id(member.get('id'), '补充资源')
        if member_id in indexed:
            raise ValueError('补充资源候选快照存在重复记录，请重新核查')
        indexed[member_id] = member

    result, seen = [], set()
    for reference in selected:
        if not isinstance(reference, Mapping):
            raise ValueError('请选择已审核的补充视频')
        member_id = _positive_id(reference.get('member_id'), '补充资源')
        path = _relative_path(reference.get('path'))
        member = indexed.get(member_id)
        if not member or member.get('batch_id') != batch_id:
            raise ValueError('所选视频不属于当前补充批次，请重新核查')
        if member.get('status') not in {'success', 'uncertain'}:
            raise ValueError('尚未确认补充资源落盘，不能发布')
        if member.get('decision') not in {'alternative', 'parts'}:
            raise ValueError('只能发布已审核的同作版本或同作连续分段')
        identity = member.get('identity')
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError('补充资源身份不可核验，请重新核查')
        stage = _absolute_folder(member.get('staging_folder'))
        if not stage.startswith(root + '/'):
            raise ValueError('候选目录不在当前补充批次内，请重新核查')
        if path not in _reviewed_paths(member.get('selected_paths')):
            raise ValueError('所选视频尚未保存内容审核，请先核查并保存判断')

        candidates = candidates_by_member.get(member_id)
        if candidates is None:
            candidates = candidates_by_member.get(str(member_id))
        if not isinstance(candidates, list):
            raise ValueError('缺少所选补充资源的落盘候选，请刷新核查')
        candidate_index = {}
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                raise ValueError('补充资源落盘候选无效，请刷新核查')
            candidate_path = _relative_path(candidate.get('path'))
            folded = candidate_path.casefold()
            if folded in candidate_index:
                raise ValueError('补充资源存在重名候选，请在 CD2 核查后重试')
            candidate_index[folded] = candidate
        candidate = candidate_index.get(path.casefold())
        if not candidate or candidate.get('path') != path:
            raise ValueError('所选视频已不在当前落盘候选中，请刷新核查')
        size = candidate.get('size')
        if type(size) is not int or size <= 0:
            raise ValueError('所选视频大小不可核验，请等待落盘后重试')
        physical_key = (stage + '/' + path).casefold()
        if physical_key in seen:
            raise ValueError('同一个补充视频不能重复发布为多个分段')
        seen.add(physical_key)
        result.append({'member_id': member_id, 'identity': identity,
                       'staging_folder': stage, 'path': path, 'size': size})
    return result
