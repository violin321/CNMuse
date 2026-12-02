"""Conservative, same-actor title candidates; scores are not identity probabilities."""
from __future__ import annotations

from collections import defaultdict
from difflib import SequenceMatcher
import hashlib
import html
import re
import unicodedata

from app.xchina_client import normalize_code

_CODE = re.compile(r'(?<![a-zA-Z0-9])([a-zA-Z]{1,8}[-_]?\d{2,8})(?![a-zA-Z0-9])')
_FORMAT_CODES = {'h264', 'h265', 'av1', 'mp4', 'hevc10'}
_GENERIC = ('高清视频', '高清', '最新作品', '最新', '视频', '作品', '福利', '日常', '自拍', '写真', '完整版', '合集', '合辑')
# A unique title candidate at or above this score can be confirmed automatically.
# Ambiguous candidates and collection-like works still stay in manual review.
AUTO_CONFIRM_THRESHOLD = 0.80


def title_key(title: str) -> str:
    """Keep semantic words/order for invalidating a review after source edits."""
    text = html.unescape(unicodedata.normalize('NFKC', title or '')).casefold()
    return ''.join(c for c in text if c.isalnum())


def title_fingerprint(title: str) -> str:
    return hashlib.sha256(title_key(title).encode()).hexdigest()


def explicit_codes(title: str) -> set[str]:
    return {code for value in _CODE.findall(unicodedata.normalize('NFKC', title or ''))
            if (code := normalize_code(value)) and code not in _FORMAT_CODES
            and not re.fullmatch(r'(?:cd|disc|part|pt)\d+', code)}


def version_key(title: str, media_type: str = '') -> tuple[str, ...]:
    text = unicodedata.normalize('NFKC', title or '').casefold()
    markers = set()
    if media_type == 'collection' or re.search(r'合集|合辑|打包|全集|全收录', text):
        markers.add('合集')
    for name, pattern in [('精编', r'精编|剪辑版|剪辑版本'), ('片段', r'片段|预告|花絮'),
                          ('完整', r'完整版|完整版本|未删减'), ('字幕', r'中字|中文字幕|双语')]:
        if re.search(pattern, text):
            markers.add(name)
    for match in re.finditer(r'(上|中|下)(?:集|部|篇)', text):
        markers.add('分段:' + match.group(1))
    numerals = {'一': '1', '二': '2', '三': '3', '四': '4', '五': '5', '六': '6', '七': '7', '八': '8', '九': '9', '十': '10'}
    for match in re.finditer(r'第([一二三四五六七八九十百千零两]+|\d+)(集|部|篇|段)', text):
        raw = match.group(1)
        value = numerals.get(raw, raw)
        if re.fullmatch(r'[一二三四五六七八九]?十[一二三四五六七八九]?', raw):
            tens, units = raw.split('十')
            value = str(int(numerals.get(tens, '1')) * 10 + int(numerals.get(units, '0')))
        markers.add('分段:' + (str(int(value)) if value.isdigit() else value))
    for match in re.finditer(r'(?<![a-z0-9])(?:cd|disc|part|pt)[\s._-]*(\d+)(?![a-z0-9])', text):
        markers.add('分段:' + str(int(match.group(1))))
    return tuple(sorted(markers))


def normalized_title(title: str, aliases: tuple[str, ...] = ()) -> str:
    text = html.unescape(unicodedata.normalize('NFKC', title or '')).casefold()
    # Strip technical noise before removing boundaries, then only the aliases
    # belonging to the explicitly associated actor. Never infer new aliases.
    text = _CODE.sub(lambda m: '' if normalize_code(m.group(1)) not in _FORMAT_CODES else m.group(0), text)
    text = re.sub(r'(?<![a-z0-9])(?:2160p|1080p|720p|4k|h264|h265|hevc|mp4|mkv)(?![a-z0-9])', '', text)
    text = title_key(text)
    for alias in sorted({title_key(a) for a in aliases if len(title_key(a)) >= 2}, key=len, reverse=True):
        text = text.replace(alias, '')
    return text


def meaningful(text: str) -> str:
    for word in _GENERIC:
        text = text.replace(word, '')
    return text


def grams(text: str) -> set[str]:
    return {text[i:i + 2] for i in range(len(text) - 1)}


def public_video(video: dict) -> dict:
    return {key: video.get(key) for key in ('id', 'code', 'title', 'media_type', 'cover_url')} | {'in_emby': bool(video.get('in_emby'))}


class TitleIndex:
    """Only receives videos already scoped to the manually associated actor."""
    def __init__(self, videos: list[dict], aliases: tuple[str, ...]):
        self.videos = {v['id']: v for v in videos}
        self.aliases = aliases
        self.texts = {v['id']: meaningful(normalized_title(v['title'], aliases))[:500] for v in videos}
        self.features = {id_: grams(text) for id_, text in self.texts.items()}
        self.versions = {v['id']: version_key(v['title'], v.get('media_type', '')) for v in videos}
        self.index = defaultdict(set)
        for id_, features in self.features.items():
            for feature in features:
                self.index[feature].add(id_)

    def candidates(self, work: dict, excluded: set[int] | None = None) -> list[dict]:
        # The source number is retained as source metadata only. It is not a
        # reliable identity key, so title similarity is evaluated for every work.
        text = meaningful(normalized_title(work['title'], self.aliases))[:500]
        if len(text) < 6 or len(set(text)) < 4:
            return []
        features, overlap = grams(text), defaultdict(int)
        versions = version_key(work['title'])
        for feature in features:
            for id_ in self.index.get(feature, ()):
                if not excluded or id_ not in excluded:
                    overlap[id_] += 1
        # Index before scoring, so large local filmographies do not require all-pairs diffs.
        shortlist = sorted((id_ for id_ in overlap if versions == self.versions[id_]),
                           key=lambda id_: (-overlap[id_], id_))[:40]
        results = []
        for id_ in shortlist:
            other, other_features = self.texts[id_], self.features[id_]
            if len(other) < 6 or len(set(other)) < 4 or versions != self.versions[id_]:
                continue
            matcher = SequenceMatcher(None, text, other, autojunk=False)
            sequence = matcher.ratio()
            dice = 2 * overlap[id_] / max(1, len(features) + len(other_features))
            longest = max((block.size for block in matcher.get_matching_blocks()), default=0)
            subset = (text in other or other in text) and min(len(text), len(other)) / max(len(text), len(other)) >= .45
            exact = text == other
            if not (exact or subset or (max(sequence, dice) >= .64 and (longest >= 6 or (overlap[id_] >= 6 and dice >= .70)))):
                continue
            reason = ('标题规范化后相同' if exact else '一个标题包含另一标题的主体' if subset
                      else '共同短语较多，存在词序或增删词差异')
            score = max(sequence, dice, .75 if subset else 0)
            results.append({**public_video(self.videos[id_]), 'reasons': [reason],
                            'warnings': ['合集名称相近不代表内容范围相同，请人工核对'] if '合集' in versions else [],
                            'score': round(score, 4)})
        results.sort(key=lambda item: (-item['score'], item['id']))
        return results[:3]

    def high_confidence_candidates(self, work: dict, excluded: set[int] | None = None) -> list[dict]:
        """Return title candidates that meet the automatic-confirm threshold."""
        return [item for item in self.candidates(work, excluded)
                if item['score'] >= AUTO_CONFIRM_THRESHOLD]
