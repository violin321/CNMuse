"""Bounded xChina metadata reader. No cookies, raw HTML, or external errors escape."""
from __future__ import annotations

import io
import json
import os
import re
import unicodedata
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from PIL import Image, UnidentifiedImageError
from app import xchina_adapter as v2

MODEL_PATH = re.compile(r'/model/id-([a-zA-Z0-9]+)\.html\Z')
VIDEO_PATH = re.compile(r'/video/id-[a-zA-Z0-9]+\.html\Z')
MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_TIMEOUT_MS = 45000
MAX_PAGES = 500
MAX_SEARCH_RESULTS = 12


class XChinaError(RuntimeError):
    """Messages are fixed, safe to persist and display.

    ``retryable`` is intentionally opt-in; parser and source-integrity errors
    must remain terminal until a human or the next scheduled cache pass checks
    them again.
    """

    def __init__(self, message: str, *, retryable: bool = False, code: str | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.code = code or ("network" if retryable else "incompatible")


def probe_urls(model_url: str) -> tuple[str, str]:
    parsed = urlsplit(model_url.strip())
    ident = v2.entity_id(parsed.path, "model")
    if (parsed.scheme != 'https' or parsed.netloc != 'xchina.co' or not ident
            or parsed.query or parsed.fragment):
        raise ValueError('仅接受 xChina 的 HTTPS 艺人资料页链接')
    return v2.canonical_entity(model_url.strip(), 'model'), f'https://xchina.co/videos/model-{ident}.html'


def endpoint_url() -> str:
    return os.getenv('FLARESOLVERR_URL', 'http://flaresolverr:8191/v1').strip()


def listing_url(model_url: str, page: int = 1) -> str:
    _, base = probe_urls(model_url)
    if not 1 <= page <= MAX_PAGES:
        raise XChinaError('分页超出安全上限，本次核查未完成')
    return base if page == 1 else base[:-5] + f'/{page}.html'


def normalize_search_query(value: str) -> str:
    value = unicodedata.normalize('NFKC', value)
    # Accept names, not URLs/operators. Validate before collapsing whitespace so
    # control characters cannot silently become an otherwise valid request.
    if any(not (c.isalnum() or c in ' ._-·・') for c in value):
        raise ValueError('请只填写姓名或别名，不要填写链接、搜索符号或控制字符')
    value = ' '.join(value.split())
    if not 2 <= len(value) <= 30 or sum(c.isalnum() for c in value) < 2:
        raise ValueError('搜索姓名需为 2–30 个字符')
    return value


def search_url(query: str) -> str:
    # The site's own comprehensive search supports profile results. In contrast,
    # /models/keyword-… currently returns an unfiltered directory even for nonsense.
    keyword = normalize_search_query(query).replace(' ', '+')
    return 'https://xchina.co/search.html?keyword=' + quote(keyword, safe='')


def _search_query(parsed) -> str | None:
    if parsed.path not in {'/search.html','/search'}:
        return None
    try:
        fields = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
        if len(fields) == 1 and fields[0][0] == ('keyword' if parsed.path == '/search.html' else 'q'):
            return normalize_search_query(fields[0][1].replace('+', ' '))
    except ValueError:
        pass
    return None


def _name_key(value: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())


def _search_avatar_url(card) -> str | None:
    """Read the profile card's image only, never other images on the search page."""
    image = card.select_one('.img img[src], img[src]')
    url = image.get('src', '') if image else ''
    if not url:
        background = card.select_one('.img[style]')
        match = re.search(r'''background-image\s*:\s*url\(\s*['"]?([^'"\s()]+)['"]?\s*\)''',
                          background.get('style', '') if background else '', re.I)
        url = match.group(1) if match else ''
    try:
        validate_avatar_url(url)
    except (XChinaError, ValueError):
        return None  # An optional, invalid photo must not discard a valid name match.
    return url


def parse_search(soup: BeautifulSoup, query: str) -> dict:
    query = normalize_search_query(query)
    if soup.select_one('main form[action="/search"]'): return v2.search(soup, query)
    root = soup.select_one('.site-search')
    field = root.select_one('.search-container .search-input') if root else None
    if not field or str(field.get('value', '')).replace('+', ' ').strip() != query:
        raise XChinaError('搜索页面未确认关键词，不能将推荐目录当作搜索结果')
    tabs = root.select_one('.tab-container')
    if not tabs:
        # The verified no-result layout still contains the search field and hot
        # keywords; a truncated/changed page is not proof of no profiles.
        if not root.select_one('.hot-keywords'):
            raise XChinaError('搜索结果结构无法识别，请稍后重试或手动填写资料链接')
        return {'query': query, 'candidates': [], 'has_more': False}
    if not tabs.select_one('.tab-navs') or not tabs.select_one('.tab-contents'):
        raise XChinaError('搜索结果结构无法识别，请稍后重试或手动填写资料链接')
    candidates, seen, more = [], set(), False
    # Only the profile tab is authoritative. Ignore names mentioned in videos,
    # photo albums, descriptions, recommendations and unlinked model-item text.
    for listing in tabs.select('.tab-contents .tab-content .model-list'):
        section = listing.find_parent(class_='tab-content')
        nav = next((n for n in tabs.select('.tab-navs .tab-nav')
                    if n.get('data-tab') == section.get('id')), None)
        if not nav or not any(t in nav.get_text() for t in ('模特', '女优', '摄影师')):
            raise XChinaError('搜索结果的艺人分区无法确认，请手动核对源站')
        more = more or bool(section.select_one('.more-line a, .pager .next:not(.disabled)'))
        cards = listing.select('.item.model')
        if not cards:
            raise XChinaError('艺人搜索列表为空或结构发生变化，请稍后重试')
        for card in cards:
            anchor = card.select_one('.title a[href]')
            name = anchor.get_text(' ', strip=True) if anchor else ''
            if not name or len(name) > 100:
                raise XChinaError('艺人搜索结果不完整，请手动核对源站')
            try:
                url, _ = probe_urls(urljoin('https://xchina.co/', anchor['href']))
            except ValueError as exc:
                raise XChinaError('艺人搜索结果包含异常资料链接，未使用该结果') from exc
            if url in seen:
                continue
            seen.add(url)
            key, needle = _name_key(name), _name_key(query)
            match = 'exact' if key == needle else 'partial' if needle in key else 'source'
            candidates.append({'name': name, 'url': url, 'match': match,
                               'avatar_source_url': _search_avatar_url(card)})
    # A model tab with a missing list is a parser failure, not a zero-result search.
    if not candidates and any('模特' in n.get_text() for n in tabs.select('.tab-nav')):
        raise XChinaError('艺人搜索列表缺失，请稍后重试或手动填写资料链接')
    candidates.sort(key=lambda c: ({'exact': 0, 'partial': 1, 'source': 2}[c['match']], c['name']))
    return {'query': query, 'candidates': candidates[:MAX_SEARCH_RESULTS],
            'has_more': more or len(candidates) > MAX_SEARCH_RESULTS}


def fetch_page(endpoint: str, url: str) -> BeautifulSoup:
    parsed = urlsplit(endpoint)
    if (parsed.scheme != 'http' or parsed.hostname not in {'flaresolverr', 'localhost', '127.0.0.1'}
            or parsed.port != 8191 or parsed.path != '/v1' or parsed.query or parsed.fragment
            or parsed.username or parsed.password):
        raise ValueError('FlareSolverr 地址须为内部 8191 端口上的 HTTP /v1 接口')
    target = urlsplit(url)
    search_query = _search_query(target)
    metadata_path = not target.query and (v2.entity_id(target.path,'model') or v2.entity_id(target.path,'video') or re.fullmatch(
        r'/videos/model-[a-zA-Z0-9]+(?:/[1-9][0-9]*)?\.html', target.path))
    person_page = v2.page_number(url)
    metadata_path = metadata_path or bool(person_page and person_page <= MAX_PAGES)
    if (target.scheme != 'https' or target.netloc != 'xchina.co' or target.fragment
            or not (metadata_path or search_query)):
        raise ValueError('仅允许读取 xChina 艺人资料、作品详情、作品分页及姓名搜索')
    try:
        with requests.post(endpoint, json={
            'cmd': 'request.get', 'url': url, 'maxTimeout': MAX_TIMEOUT_MS,
        }, timeout=(4, 60), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise XChinaError('FlareSolverr 返回非正常状态，请检查配套服务', retryable=True)
            chunks, size = [], 0
            for chunk in response.iter_content(chunk_size=65536):
                size += len(chunk)
                if size > MAX_HTML_BYTES + 1024 * 1024:
                    raise XChinaError('FlareSolverr 响应过大')
                chunks.append(chunk)
            data = json.loads(b''.join(chunks))
    except (requests.RequestException, ValueError) as exc:
        raise XChinaError('FlareSolverr 不可用或响应格式异常，请检查配套服务', retryable=True) from exc
    if not isinstance(data, dict) or data.get('status') != 'ok' or not isinstance(data.get('solution'), dict):
        raise XChinaError('FlareSolverr 未能完成请求；可能仍被拦截，请稍后手动重试', retryable=True)
    solution = data['solution']
    html = solution.get('response', '')
    if not isinstance(html, str) or len(html.encode('utf-8')) > MAX_HTML_BYTES:
        raise XChinaError('外站页面过大或为空')
    final = urlsplit(str(solution.get('url', '')))
    legacy_list = re.fullmatch(r'/videos/model-([a-zA-Z0-9]+)(?:/([1-9][0-9]*))?\.html', target.path)
    same_entity = any(v2.entity_id(target.path,k) and v2.entity_id(target.path,k)==v2.entity_id(final.path,k) for k in ('model','video'))
    list_redirect = bool(legacy_list and v2.page_number(final.geturl()) == int(legacy_list.group(2) or 1))
    same_route = final.path == target.path or same_entity or list_redirect or bool(search_query and _search_query(final)==search_query)
    if (final.scheme != 'https' or final.netloc != 'xchina.co' or not same_route
            or final.fragment or (search_query and _search_query(final) != search_query)
            or (not search_query and final.query and not list_redirect and not person_page)
            or (person_page and (final.path != target.path or v2.page_number(final.geturl()) != person_page))):
        raise XChinaError('外站发生跳转，未读取到预期页面')
    if solution.get('status') != 200 or not html.strip():
        raise XChinaError('外站返回非正常页面，本次核查未完成', retryable=True)
    soup = BeautifulSoup(html, 'html.parser')
    title = soup.title.get_text(' ', strip=True) if soup.title else ''
    if (soup.select_one('#cf-wrapper, #challenge-form') or 'Attention Required!' in title
            or 'Just a moment' in title or 'cf-challenge' in html[:10000]):
        raise XChinaError('仍被 Cloudflare 拦截；不能据此判断作品是否缺失', retryable=True)
    soup._xchina_final_url = final.geturl()
    if list_redirect:
        canonical = v2.canonical_url(soup)
        if not canonical or urlsplit(canonical).path != final.path:
            raise XChinaError('新版作品跳转缺少规范链接，未读取结果')
    return soup


def parse_profile(soup: BeautifulSoup, model_url: str) -> dict:
    probe_urls(model_url)
    if v2.is_v2(soup, 'model'): return v2.profile(soup, model_url)
    card, heading = soup.select_one('.object-card'), soup.select_one('h1')
    if not card or not heading or not heading.get_text(strip=True):
        raise XChinaError('艺人资料结构无法识别，未覆盖已有资料')
    description = card.select_one('.object-info .description')
    avatar = card.select_one('.object-avatar img')
    avatar_url = urljoin(model_url, avatar.get('src', '')) if avatar else ''
    if avatar_url:
        validate_avatar_url(avatar_url)
    # External notes remain separate from local artist identity and subscription metadata.
    return {
        'name': heading.get_text(' ', strip=True)[:100],
        'description': description.get_text(' ', strip=True)[:1500] if description else '',
        'tags': list(dict.fromkeys(e.get_text(' ', strip=True)[:40]
                                  for e in card.select('.object-info .tags a')))[:15],
        'avatar_source_url': avatar_url,
    }


def normalize_code(value: str) -> str | None:
    match = re.fullmatch(r'([a-zA-Z]{1,8})[-_]?(\d{2,8})', value.strip())
    return (match.group(1) + match.group(2)).lower() if match else None


def explicit_code(title: str) -> str | None:
    matches = re.findall(r'(?<![a-zA-Z0-9])([a-zA-Z]{1,8}[-_]?\d{2,8})(?![a-zA-Z0-9])', title)
    codes = {normalize_code(value) for value in matches}
    codes.difference_update({'h264', 'h265', 'av1', 'mp4', 'hevc10', None})
    codes = {code for code in codes if not re.fullmatch(r'(?:cd|disc|part|pt)\d+', code)}
    return next(iter(codes)) if len(codes) == 1 else None


def parse_listing(soup: BeautifulSoup, model_url: str, page: int, expected_name: str | None = None) -> dict:
    expected_url = listing_url(model_url, page)
    if v2.is_v2(soup, 'listing'): return v2.listing(soup, model_url, page, expected_name)
    heading = soup.select_one('h1.hero-title-item')
    cards = soup.select('.item.video')
    if (not heading or not re.match(r'^模特[：:]\s*\S', heading.get_text(' ', strip=True))
            or not cards):
        # An empty page is not proof of an empty filmography.
        raise XChinaError('作品列表为空或结构变化，不能据此认定没有遗漏')
    root = probe_urls(model_url)[1][:-5]
    page_pattern = re.compile(re.escape(root) + r'/(\d+)\.html\Z')
    page_numbers = {1}
    pagers = soup.select('.pager')
    current_pages = set()
    for pager in pagers:
        for a in pager.select('a[href]'):
            href = urljoin(expected_url, a['href']).split('#')[0]
            match = page_pattern.fullmatch(href)
            if href != root + '.html' and not match:
                raise XChinaError('分页链接无法识别，本次核查未完成')
            number = int(match.group(1)) if match else 1
            page_numbers.add(number)
            if 'current' in a.get('class', []):
                current_pages.add(number)
    total_pages = max(page_numbers) if pagers else None
    if pagers and (total_pages > MAX_PAGES or page > total_pages or current_pages != {page}):
        raise XChinaError('分页数量或当前页异常，本次核查未完成')
    works = {}
    for card in cards:
        link = card.select_one('.title a[href]')
        if not link or not link.get_text(strip=True):
            raise XChinaError('存在无法读取的作品卡片，本次核查未完成')
        url = urljoin(expected_url, link['href'])
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.netloc != 'xchina.co'
                or not VIDEO_PATH.fullmatch(parsed.path) or parsed.query or parsed.fragment):
            raise XChinaError('存在异常作品链接，本次核查未完成')
        title = link.get_text(' ', strip=True)[:500]
        works[url] = {'url': url, 'title': title, 'code': explicit_code(title)}
    if len(works) != len(cards):
        raise XChinaError('当前分页出现重复作品，本次核查未完成')
    return {'total_pages': total_pages, 'pagination_confirmed': bool(pagers), 'works': list(works.values())}


def validate_avatar_url(url: str) -> None:
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.netloc != 'upload.xchina.io'
            or not parsed.path.startswith('/') or parsed.query or parsed.fragment):
        raise XChinaError('头像来源不在允许范围，未下载')


def fetch_avatar(url: str) -> bytes:
    validate_avatar_url(url)
    limit = 8 * 1024 * 1024
    try:
        with requests.get(url, headers={'Referer': 'https://xchina.co/', 'User-Agent': 'CNMuse/1.13'},
                          timeout=(5, 15), allow_redirects=False, stream=True) as response:
            if response.status_code != 200 or not response.headers.get('Content-Type', '').startswith('image/'):
                raise XChinaError('头像下载失败，资料已保留，可稍后重新刷新')
            chunks, size = [], 0
            for chunk in response.iter_content(65536):
                size += len(chunk)
                if size > limit:
                    raise XChinaError('头像超过大小限制，未缓存')
                chunks.append(chunk)
        with Image.open(io.BytesIO(b''.join(chunks))) as image:
            if image.width * image.height > 20_000_000:
                raise XChinaError('头像像素超限，未缓存')
            image.load()
            image.thumbnail((600, 600))
            output = io.BytesIO()
            image.convert('RGB').save(output, format='JPEG', quality=85)
            return output.getvalue()
    except (requests.RequestException, OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise XChinaError('头像下载或解码失败，资料已保留，可稍后重新刷新') from exc
