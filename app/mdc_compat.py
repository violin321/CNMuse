"""Conservative Madouqu-to-MDC legacy DOM compatibility boundary.

Only explicitly mapped works and exact known taxonomy terms are exposed. This
module never changes CNMuse/MDC databases, submits tasks or accesses media files.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import html
from io import BytesIO
import ipaddress
import json
import re
import socket
import sqlite3
import threading
import time
from urllib.parse import urljoin, urlsplit
import warnings

from PIL import Image
import requests

from app.source_metadata import resolve_detail_terms
from app.source_parser import PARSER_VERSION, SourceParseError, parse_detail, validate_detail_url

COMPAT_VERSION = 'mdc-madouqu-20261110.2'
_CODE = re.compile(r'^[A-Za-z0-9_-]+$')
_NUMBER = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{1,79}$')
_SHA = re.compile(r'^[a-f0-9]{64}$')
_IMAGE_ROUTE = re.compile(r'^/wp-content/uploads/mdc-compat/([A-Za-z0-9_-]+)/([a-f0-9]{64})\.(jpg|png|webp)$')


class CompatError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class WorkMapping:
    source_code: str
    mdc_number: str
    detail_url: str
    source_task_id: int
    source_path_sha256: str


@dataclass(frozen=True)
class ValidatedImage:
    data: bytes
    content_type: str
    extension: str
    sha256: str
    width: int
    height: int
    source_url: str


@dataclass(frozen=True)
class CompatWork:
    mapping: WorkMapping
    title: str
    actors: tuple[str, ...]
    studios: tuple[str, ...]
    release: str
    post_id: int
    image: ValidatedImage
    observed_at: str
    parser_version: str

    def evidence(self):
        return {'source_code': self.mapping.source_code, 'mdc_number': self.mapping.mdc_number,
                'detail_url': self.mapping.detail_url, 'post_id': self.post_id,
                'title_sha256': hashlib.sha256(self.title.encode()).hexdigest(),
                'actor_names': list(self.actors), 'studio_names': list(self.studios),
                'release': self.release, 'image_sha256': self.image.sha256,
                'image_dimensions': [self.image.width, self.image.height],
                'image_bytes': len(self.image.data), 'image_source_url': self.image.source_url,
                'observed_at': self.observed_at, 'parser_version': self.parser_version}


def taxonomy_connection(snapshot):
    """Create a private read-only taxonomy view from an explicitly scoped export."""
    conn = sqlite3.connect(':memory:', check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript('''CREATE TABLE actors(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
        tag_url TEXT, wordpress_tag_id INTEGER, canonical_actor_id INTEGER);
        CREATE TABLE actor_source_aliases(name TEXT PRIMARY KEY, actor_id INTEGER NOT NULL);
        CREATE TABLE studios(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, slug TEXT,
        source_url TEXT, wordpress_category_id INTEGER);''')
    for row in snapshot.get('actors', []):
        conn.execute('INSERT INTO actors VALUES(?,?,?,?,?)',
                     (row['id'], row['name'], row.get('tag_url'), row.get('wordpress_tag_id'), row.get('canonical_actor_id')))
    for row in snapshot.get('actor_source_aliases', []):
        conn.execute('INSERT INTO actor_source_aliases VALUES(?,?)', (row['name'], row['actor_id']))
    for row in snapshot.get('studios', []):
        conn.execute('INSERT INTO studios VALUES(?,?,?,?,?)',
                     (row['id'], row['name'], row.get('slug'), row.get('source_url'), row.get('wordpress_category_id')))
    conn.commit()
    conn.execute('PRAGMA query_only=ON')
    return conn


def mappings_from_config(config):
    mappings, numbers = {}, {}
    for row in config.get('work_mappings', []):
        mapping = WorkMapping(**{key: row[key] for key in WorkMapping.__dataclass_fields__})
        if (not _CODE.fullmatch(mapping.source_code) or not _NUMBER.fullmatch(mapping.mdc_number)
                or type(mapping.source_task_id) is not int or mapping.source_task_id < 1
                or not _SHA.fullmatch(mapping.source_path_sha256)):
            raise CompatError('invalid_explicit_mapping')
        try:
            validated = validate_detail_url(mapping.detail_url, base_url=config['source_base'], aliases=config.get('source_aliases', ''))
        except SourceParseError as error:
            raise CompatError(error.reason) from None
        if validated['code'].casefold() != mapping.source_code.casefold():
            raise CompatError('mapping_detail_identity_conflict')
        if mapping.source_code.casefold() in mappings or mapping.mdc_number.casefold() in numbers:
            raise CompatError('ambiguous_explicit_mapping')
        mappings[mapping.source_code.casefold()] = mapping
        numbers[mapping.mdc_number.casefold()] = mapping
    if not mappings:
        raise CompatError('missing_explicit_mapping')
    return mappings, numbers


class BoundedFetcher:
    def __init__(self, *, image_hosts, allowed_test_hosts=(), timeout=15, session=None, user_agent=None, proxies=None, flaresolverr_url=None, solver_session=None):
        self.image_hosts = {str(h).lower().rstrip('.') for h in image_hosts}
        self.allowed_test_hosts = {str(h).lower().rstrip('.') for h in allowed_test_hosts}
        self.timeout = timeout
        self.flaresolverr_url = str(flaresolverr_url or '').rstrip('/')
        self.solver_session = solver_session or requests.Session()
        self.solver_session.trust_env = False
        if self.flaresolverr_url:
            solver = urlsplit(self.flaresolverr_url)
            if solver.scheme not in {'http', 'https'} or not solver.hostname or solver.username or solver.password or solver.query or solver.fragment or solver.path not in ('', '/v1'):
                raise CompatError('invalid_solver_url')
        self.session = session or requests.Session()
        self.session.trust_env = False
        self.session.proxies = dict(proxies or {})
        self.user_agent = user_agent or 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

    def _url(self, url, *, image=False):
        try:
            parsed = urlsplit(url)
            host = (parsed.hostname or '').lower().rstrip('.')
            port = parsed.port
        except ValueError:
            raise CompatError('invalid_fetch_url') from None
        if (not host or parsed.username is not None or parsed.password is not None
                or parsed.fragment or re.search(r'[\x00-\x20\\]', url)):
            raise CompatError('invalid_fetch_url')
        if image and host not in self.image_hosts:
            raise CompatError('unapproved_image_host')
        if host in self.allowed_test_hosts:
            if parsed.scheme not in {'http', 'https'}:
                raise CompatError('invalid_fetch_scheme')
            return
        if parsed.scheme != 'https' or port not in (None, 443):
            raise CompatError('invalid_fetch_scheme')
        try:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            raise CompatError('fetch_dns_failed') from None
        if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
            raise CompatError('nonpublic_fetch_address')

    def fetch(self, url, *, image=False, validate_redirect=None):
        try:
            return self._direct(url, image=image, validate_redirect=validate_redirect)
        except CompatError as error:
            if (not image and self.flaresolverr_url and error.reason in {'source_http_403', 'source_http_503'}):
                return self._solver(url, validate_redirect=validate_redirect)
            raise

    def _solver(self, url, *, validate_redirect=None):
        self._url(url)
        endpoint = self.flaresolverr_url if self.flaresolverr_url.endswith('/v1') else self.flaresolverr_url + '/v1'
        try:
            response = self.solver_session.post(endpoint, json={'cmd': 'request.get', 'url': url, 'maxTimeout': 20000},
                                                timeout=(5, 30), allow_redirects=False, stream=True)
            with response:
                if response.status_code != 200:
                    raise CompatError('solver_http_failed')
                payload = json.loads(self._bounded_body(response, 4 * 1024 * 1024).decode('utf-8'))
        except (requests.RequestException, ValueError):
            raise CompatError('solver_request_failed') from None
        solution = payload.get('solution') if isinstance(payload, dict) else None
        if not isinstance(solution, dict) or payload.get('status') != 'ok' or solution.get('status') != 200:
            raise CompatError('solver_solution_failed')
        final, text = solution.get('url'), solution.get('response')
        if not isinstance(final, str) or not final or not isinstance(text, str) or not text or len(text.encode()) > 2 * 1024 * 1024:
            raise CompatError('solver_invalid_solution')
        if validate_redirect:
            validate_redirect(final)
        self._url(final)
        return text.encode(), final, 'text/html; charset=utf-8'

    def _direct(self, url, *, image=False, validate_redirect=None):
        current = url
        for _ in range(4):
            self._url(current, image=image)
            try:
                response = self.session.get(current, timeout=(5, self.timeout), allow_redirects=False,
                                            stream=True, headers={'User-Agent': self.user_agent, 'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                                                     'Accept': 'image/*' if image else 'text/html,application/xhtml+xml'})
            except requests.RequestException:
                raise CompatError('source_fetch_failed') from None
            with response:
                if response.status_code in (301, 302, 303, 307, 308):
                    target = urljoin(current, response.headers.get('Location', ''))
                    if not response.headers.get('Location'):
                        raise CompatError('invalid_redirect')
                    if validate_redirect:
                        validate_redirect(target)
                    self._url(target, image=image)
                    current = target
                    continue
                if response.status_code != 200:
                    raise CompatError('source_http_' + str(response.status_code))
                limit = 20 * 1024 * 1024 if image else 2 * 1024 * 1024
                return self._bounded_body(response, limit), current, response.headers.get('Content-Type', '')
        raise CompatError('too_many_redirects')

    def _bounded_body(self, response, limit):
        try:
            declared = int(response.headers.get('Content-Length', '0'))
        except ValueError:
            raise CompatError('invalid_content_length') from None
        if declared < 0 or declared > limit:
            raise CompatError('source_body_too_large')
        chunks, length = [], 0
        deadline = time.monotonic() + max(self.timeout, 30)
        try:
            for chunk in response.iter_content(8192):
                length += len(chunk)
                if length > limit:
                    raise CompatError('source_body_too_large')
                if time.monotonic() > deadline:
                    raise CompatError('source_body_timeout')
                chunks.append(chunk)
        except requests.RequestException:
            raise CompatError('source_body_failed') from None
        return b''.join(chunks)



def validate_image(data, *, source_url, content_type=''):
    if not content_type.lower().startswith('image/'):
        raise CompatError('invalid_image_content_type')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as picture:
                width, height, kind = picture.width, picture.height, picture.format
                if width < 300 or height < 300 or width * height > 40_000_000:
                    raise CompatError('invalid_image_dimensions')
                if kind not in {'JPEG', 'PNG', 'WEBP'} or getattr(picture, 'is_animated', False):
                    raise CompatError('invalid_image_format')
                picture.verify()
            with Image.open(BytesIO(data)) as decoded:
                decoded.load()
    except CompatError:
        raise
    except Exception:
        raise CompatError('invalid_image_bytes') from None
    extension, mime = {'JPEG': ('jpg', 'image/jpeg'), 'PNG': ('png', 'image/png'), 'WEBP': ('webp', 'image/webp')}[kind]
    return ValidatedImage(data, mime, extension, hashlib.sha256(data).hexdigest(), width, height, source_url)


class CompatibilityEngine:
    def __init__(self, config, *, taxonomy, fetcher=None, clock=time.monotonic):
        if config.get('schema_version') != 1:
            raise CompatError('unsupported_config_schema')
        self.config = config
        self.by_code, self.by_number = mappings_from_config(config)
        self.taxonomy = taxonomy
        self.fetcher = fetcher or BoundedFetcher(image_hosts=config.get('image_hosts', []), user_agent=config.get('user_agent'), flaresolverr_url=config.get('flaresolverr_url'))
        self.clock = clock
        self._cache = {}
        self._lock = threading.RLock()
        self.ttl = min(max(int(config.get('cache_ttl_seconds', 300)), 1), 900)

    def mapping_for_number(self, number):
        try:
            return self.by_number[str(number).casefold()]
        except KeyError:
            raise CompatError('unmapped_number') from None

    def work(self, code):
        try:
            mapping = self.by_code[str(code).casefold()]
        except KeyError:
            raise CompatError('unmapped_source_code') from None
        with self._lock:
            cached = self._cache.get(mapping.source_code)
            if cached and self.clock() - cached[0] < self.ttl:
                return cached[1]

            def verify_redirect(url):
                try:
                    identity = validate_detail_url(url, base_url=self.config['source_base'], aliases=self.config.get('source_aliases', ''))
                except SourceParseError as error:
                    raise CompatError(error.reason) from None
                if identity['code'].casefold() != mapping.source_code.casefold():
                    raise CompatError('detail_identity_conflict')

            raw, final, content_type = self.fetcher.fetch(mapping.detail_url, validate_redirect=verify_redirect)
            if 'html' not in content_type.lower():
                raise CompatError('invalid_detail_content_type')
            try:
                parsed = parse_detail(raw.decode('utf-8', errors='strict'), requested_url=mapping.detail_url,
                                      final_url=final, base_url=self.config['source_base'], aliases=self.config.get('source_aliases', ''))
                resolved = resolve_detail_terms(self.taxonomy, parsed, base_url=self.config['source_base'], aliases=self.config.get('source_aliases', ''))
            except SourceParseError as error:
                raise CompatError(error.reason) from None
            except UnicodeError:
                raise CompatError('invalid_detail_encoding') from None
            bad = set(resolved.get('warnings', [])) & {'unknown_actor_tag', 'unverified_actor_term', 'actor_term_conflict', 'unknown_studio_term', 'studio_term_conflict',
                    'missing_actor_tags', 'missing_cover', 'missing_canonical', 'missing_publish_time'}
            if bad:
                raise CompatError(sorted(bad)[0])
            if (not resolved.get('actor_names') or not resolved.get('verified_actor_ids') or not resolved.get('studio_names')
                    or not resolved.get('verified_studio_ids') or not resolved.get('cover_url') or not resolved.get('publish_time') or not resolved.get('post_id')):
                raise CompatError('incomplete_verified_metadata')
            image_data, image_final, image_type = self.fetcher.fetch(resolved['cover_url'], image=True)
            image = validate_image(image_data, source_url=image_final, content_type=image_type)
            release = datetime.fromisoformat(resolved['publish_time'].replace('Z', '+00:00')).date().isoformat()
            work = CompatWork(mapping, resolved['title'], tuple(resolved['actor_names']), tuple(resolved['studio_names']),
                              release, resolved['post_id'], image, datetime.now(timezone.utc).isoformat(), PARSER_VERSION)
            self._cache[mapping.source_code] = (self.clock(), work)
            return work


def image_path(work):
    return f'/wp-content/uploads/mdc-compat/{work.mapping.source_code}/{work.image.sha256}.{work.image.extension}'


def render_detail(work, public_base):
    h, base = html.escape, public_base.rstrip('/')
    detail = base + '/video/' + work.mapping.source_code + '/'
    cover = base + image_path(work)
    return f'''<!doctype html><html><head><meta charset="utf-8">
<link rel="canonical" href="{h(detail)}"><meta property="og:url" content="{h(detail)}">
<meta property="og:title" content="{h(work.title)}"><meta property="og:image" content="{h(cover)}"></head>
<body class="single postid-{work.post_id}"><article class="entry post-{work.post_id}">
<div class="cao_entry_header"><header><h1>{h(work.title)}</h1>
<span class="meta-category">{''.join('<a>' + h(name) + '</a>' for name in work.studios)}</span>
<time datetime="{work.release}T00:00:00+08:00">{work.release}</time></header></div>
<div class="entry-content u-text-format u-clearfix"><p>番號：{h(work.mapping.mdc_number)}</p>
<p>片名：{h(work.title)}</p><p>女郎：{h(' / '.join(work.actors))}</p>
<p><img src="{h(cover)}" alt="cover"></p></div></article></body></html>'''


def render_search(work, public_base):
    link = public_base.rstrip('/') + '/video/' + work.mapping.source_code + '/'
    return f'''<!doctype html><html><head><meta charset="utf-8"></head>
<body class="search search-results"><main><div class="row posts-wrapper"><article class="post">
<div class="entry-wrapper"><h2 class="entry-title"><a href="{html.escape(link)}">{html.escape(work.mapping.mdc_number + ' ' + work.title)}</a></h2></div>
<div class="entry-media"><div><a href="{html.escape(link)}"><img src="{html.escape(public_base.rstrip('/') + image_path(work))}" alt="{html.escape(work.mapping.mdc_number)}"></a></div></div>
</article></div></main></body></html>'''
