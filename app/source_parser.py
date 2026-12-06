"""Pure, conservative Madouqu HTML parsing.

No network, settings or database access belongs here.  Actor tags are source
observations, not confirmed performer relationships; callers must resolve them
against their known actor taxonomy before changing attribution.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import re
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

from app.source_urls import source_host_aliases
from app.source_identity import normalize_detail_slug

PARSER_VERSION = 'madouqu-20261111.1'
MAX_VERIFIED_ACTORS_PER_DETAIL = 12
_SITE_TITLE_SUFFIX_RE = re.compile(r'\s*[–—-]\s*麻豆区\s*$')
_DETAIL_PATH = re.compile(r'^/video/([^/]+)/?$')
_ARCHIVE_PATH = re.compile(r'^/video/tag/([^/]+?)(?:/page/([1-9][0-9]*))?/?$')
_PLACEHOLDER = re.compile(r'placeholder|no[-_]?image|spacer\.|transparent\.gif|blank\.(?:gif|png)', re.I)


class SourceParseError(ValueError):
    """A page cannot safely be consumed as the requested source document."""

    def __init__(self, reason: str, message: str = ''):
        self.reason = reason
        super().__init__(message or reason)


def _aliases_text(aliases) -> str:
    return aliases if isinstance(aliases, str) else ','.join(aliases or ())


def _source_url(value: str, *, base_url: str, aliases: str = '') -> str:
    raw = str(value or '').strip()
    if not raw or re.search(r'[\x00-\x20\\]', raw):
        raise SourceParseError('invalid_url', '来源地址为空或包含无效字符')
    try:
        base = urlsplit(base_url)
        resolved = urlsplit(urljoin(base_url.rstrip('/') + '/', raw))
        port = resolved.port
        base_port = base.port
        host = (resolved.hostname or '').rstrip('.').lower()
    except (ValueError, TypeError):
        raise SourceParseError('invalid_url', '来源地址无法解析') from None
    if (resolved.scheme not in {'http', 'https'} or not host or
            resolved.username is not None or resolved.password is not None or
            resolved.query or resolved.fragment):
        raise SourceParseError('invalid_url', '来源地址类型或凭据、查询参数无效')
    if host not in source_host_aliases(base_url, _aliases_text(aliases)):
        raise SourceParseError('external_url', '来源地址不属于已配置站点或别名')
    default_port = 443 if resolved.scheme == 'https' else 80
    allowed_port = base_port if host == (base.hostname or '').rstrip('.').lower() and base_port is not None else default_port
    if port is not None and port != allowed_port:
        raise SourceParseError('invalid_port', '来源地址端口不匹配')
    if re.search(r'%(?:2f|5c)', resolved.path, re.I):
        raise SourceParseError('invalid_path', '来源路径不能包含编码的路径分隔符')
    # Known aliases are normalized only after the full original URL passed policy.
    return urlunsplit((base.scheme or resolved.scheme, base.netloc, resolved.path, '', ''))


def _detail_identity(value: str, *, base_url: str, aliases: str = '') -> tuple[str, str]:
    url = _source_url(value, base_url=base_url, aliases=aliases)
    match = _DETAIL_PATH.fullmatch(urlsplit(url).path)
    if not match:
        raise SourceParseError('not_detail_url', '来源地址不是完整作品详情路径')
    code = match.group(1)
    try:
        normalized = normalize_detail_slug(code)
    except ValueError:
        raise SourceParseError('not_detail_url', '来源地址不是完整作品详情路径') from None
    # Existing ASCII callers preserve their display spelling; Unicode works
    # use one canonical encoded identity across href/canonical/final URL.
    if not re.fullmatch(r'[A-Za-z0-9_-]+', code):
        code = normalized
    return code, urlunsplit((*urlsplit(url)[:2], '/video/' + code + '/', '', ''))


def _archive_identity(value: str, *, base_url: str, aliases: str = '') -> tuple[str, int, str]:
    url = _source_url(value, base_url=base_url, aliases=aliases)
    match = _ARCHIVE_PATH.fullmatch(urlsplit(url).path)
    if not match:
        raise SourceParseError('not_archive_url', '来源地址不是艺人归档路径')
    slug = unquote(match.group(1))
    if not slug.strip() or slug in {'.', '..'} or re.search(r'[/\\\x00-\x1f]', slug):
        raise SourceParseError('invalid_archive_slug', '归档标签无效')
    page = int(match.group(2) or 1)
    path = '/video/tag/' + quote(slug, safe='-_~') + '/'
    if page != 1:
        path += f'page/{page}/'
    return slug, page, urlunsplit((*urlsplit(url)[:2], path, '', ''))


def validate_detail_url(url: str, *, base_url: str, aliases: str = '') -> dict:
    """Validate before a network request; preserve source slug punctuation."""
    code, canonical = _detail_identity(url, base_url=base_url, aliases=aliases)
    return {'url': canonical, 'code': code}


def validate_archive_url(url: str, *, base_url: str, aliases: str = '') -> dict:
    """Validate a source tag/page URL before a network request."""
    slug, page, canonical = _archive_identity(url, base_url=base_url, aliases=aliases)
    return {'url': canonical, 'tag_slug': slug, 'page_number': page}


def _head_urls(soup: BeautifulSoup) -> list[str]:
    head = soup.head or soup
    values = [x.get('href', '') for x in head.select('link[rel~="canonical"]')]
    values.extend(x.get('content', '') for x in head.select('meta[property="og:url"]'))
    return [str(value).strip() for value in values if str(value).strip()]


def _meta(soup: BeautifulSoup, name: str) -> str:
    element = (soup.head or soup).find('meta', property=name)
    return str(element.get('content', '')).strip() if element else ''


def _class_ids(node: Tag | None, prefix: str) -> set[int]:
    if node is None:
        return set()
    return {int(match.group(1)) for token in node.get('class', [])
            if (match := re.fullmatch(re.escape(prefix) + r'([0-9]+)', str(token)))}


def _main_post_id(main: Tag, body: Tag | None) -> int | None:
    ids = _class_ids(main, 'post-')
    if re.fullmatch(r'post-[0-9]+', str(main.get('id', ''))):
        ids.add(int(main['id'][5:]))
    ids.update(_class_ids(body, 'postid-'))
    if len(ids) > 1:
        raise SourceParseError('post_id_conflict', '主作品与页面 WordPress ID 不一致')
    return next(iter(ids), None)


def _main_article(soup: BeautifulSoup) -> tuple[Tag, str]:
    current = soup.select('article.entry')
    if len(current) > 1:
        raise SourceParseError('ambiguous_main_article', '详情包含多个主作品文章')
    if current:
        return current[0], 'entry'
    # This compatibility branch covers the confirmed old rule shape only. It
    # never treats the whole document as an article to accommodate tiny fixtures.
    legacy = [article for article in soup.select('main article.post, main article.hentry')
              if article.select_one('h1.entry-title, .cao_entry_header header h1')
              and article.select_one('.entry-content')
              and 'resource-card' not in article.get('class', [])]
    unique = list({id(node): node for node in legacy}.values())
    if len(unique) != 1:
        raise SourceParseError('unrecognized_detail_template', '无法确认唯一主作品文章')
    return unique[0], 'legacy-rule'


def _owned(node: Tag, main: Tag) -> bool:
    """Reject nested recommendation cards or independently nested articles."""
    for ancestor in node.parents:
        if ancestor is main:
            return True
        if isinstance(ancestor, Tag) and (ancestor.name == 'article' or
                'resource-card' in ancestor.get('class', [])):
            return False
    return node is main


def _cover(value: str, final_url: str) -> str:
    value = str(value or '').strip()
    if not value:
        return ''
    try:
        url = urljoin(final_url, value)
        parsed = urlsplit(url)
        _ = parsed.port
    except ValueError:
        return ''
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or
            parsed.username is not None or parsed.password is not None or
            _PLACEHOLDER.search(parsed.path)):
        return ''
    return url


def _lead_srcset_origin(body: Tag, main: Tag, cover: str, *, base_url: str,
                        final_url: str) -> str:
    """Recover only an origin explicitly declared by the same main lead image.

    Some current pages retain a retired host in og:image/src while that exact
    lead's WordPress srcset declares the current origin. Never infer a host
    replacement from the old URL alone or consume a recommendation's srcset.
    """
    base, selected = urlsplit(base_url), urlsplit(cover)
    source_host = (base.hostname or '').lower().rstrip('.')
    if not cover or selected.hostname == source_host or base.scheme != 'https':
        return ''
    leads = [node for node in body.select('img.mdqn-article-lead') if _owned(node, main)]
    if not leads:
        return ''
    if len(leads) != 1:
        raise SourceParseError('ambiguous_cover_lead', '无法确认唯一主作品封面图片')
    lead = leads[0]
    raw_srcset = str(lead.get('srcset') or '').strip()
    if not raw_srcset:
        return ''

    def invalid():
        raise SourceParseError('invalid_cover_srcset', '主作品封面 srcset 来源或图片路径不一致')

    sources = [_cover(lead.get(key), final_url) for key in ('data-src', 'src') if lead.get(key)]
    decoded_path = unquote(selected.path)
    if (cover not in sources or any(urlsplit(value).path != selected.path for value in sources)
            or selected.query or selected.fragment or not selected.path.startswith('/wp-content/uploads/')
            or any(part in {'.', '..'} for part in decoded_path.split('/'))
            or re.search(r'[\x00-\x20\\]', decoded_path)
            or re.search(r'%(?:2f|5c)', selected.path, re.I)
            or not re.search(r'\.(?:jpe?g|png|webp)$', selected.path, re.I)):
        invalid()
    declared_width = str(lead.get('width') or '')
    if not re.fullmatch(r'[1-9][0-9]{0,4}', declared_width) or len(raw_srcset) > 16384:
        invalid()
    members = raw_srcset.split(',')
    # The first-party CDN declares the original and separate WordPress thumbnails.
    # A lead's HTML display width can be smaller than its intrinsic image width.
    if (source_host in {'madouqu.com', 'www.madouqu.com'}
            and selected.netloc in {'img.madouqu.com', 'md.hm1225.cyou'}
            and selected.scheme == 'https' and raw_srcset.startswith('https://img.madouqu.com/')):
        original = 'https://img.madouqu.com' + selected.path
        stem, extension = original.rsplit('.', 1)
        thumbnail = re.compile(re.escape(stem) + r'-(?:responsive-)?([1-9][0-9]{0,4})x[1-9][0-9]{0,4}\.'
                               + re.escape(extension))
        original_declared = False
        if len(members) > 32 or any(value != cover for value in sources):
            invalid()
        for member in members:
            parts = member.split()
            if len(parts) != 2 or not re.fullmatch(r'[1-9][0-9]{0,4}w', parts[1]):
                invalid()
            url, width = parts
            if url == original:
                original_declared = True
            else:
                match = thumbnail.fullmatch(url)
                if not match or match[1] + 'w' != width:
                    invalid()
        if not original_declared:
            invalid()
        return original

    if len(members) > 16:
        invalid()
    original_declared = False
    expected_path = '/' + source_host + selected.path
    for member in members:
        parts = member.strip().split()
        if len(parts) != 2 or not re.fullmatch(r'[1-9][0-9]{0,4}w', parts[1]):
            invalid()
        try:
            proxy = urlsplit(parts[0])
            params = parse_qsl(proxy.query, keep_blank_values=True, strict_parsing=True)
            port = proxy.port
        except ValueError:
            invalid()
        if (proxy.scheme != 'https' or proxy.hostname != 'i0.wp.com' or port not in (None, 443)
                or proxy.username is not None or proxy.password is not None or proxy.fragment
                or proxy.path != expected_path or re.search(r'[\x00-\x20\\]', parts[0])
                or len({key for key, _ in params}) != len(params)):
            invalid()
        query = dict(params)
        width = parts[1][:-1]
        if query.get('ssl') != '1':
            invalid()
        if set(query) == {'w', 'ssl'} and query['w'] == width:
            original_declared |= width == declared_width
        elif set(query) == {'resize', 'ssl'} and re.fullmatch(r'[1-9][0-9]{0,4},[1-9][0-9]{0,4}', query['resize']):
            if query['resize'].split(',')[0] != width:
                invalid()
        else:
            invalid()
    if not original_declared:
        invalid()
    return urlunsplit(('https', source_host, selected.path, '', ''))


def _tag_candidates(main: Tag, *, base_url: str, aliases: str) -> list[dict]:
    selector = '.card-meta a[href]' if 'resource-card' in main.get('class', []) else '.entry-header .card-meta a[href], .entry-header .entry-meta a[href], .tags-links a[href], .entry-tags a[href]'
    anchors = list(main.select(selector))
    for paragraph in main.select('.entry-content p'):
        if _owned(paragraph, main) and re.match(r'^\s*(?:女郎|演员|演員|艺人|藝人|女优|女優)\s*[：:]', paragraph.get_text(' ', strip=True)):
            anchors.extend(paragraph.select('a[href]'))
    tags = []
    seen = set()
    for anchor in anchors:
        if not _owned(anchor, main):
            continue
        try:
            slug, page, url = _archive_identity(anchor.get('href', ''), base_url=base_url, aliases=aliases)
        except SourceParseError:
            continue
        name = anchor.get_text(' ', strip=True)
        if page != 1 or not name or url in seen:
            continue
        seen.add(url)
        explicit_id = str(anchor.get('data-term-id', '')).strip()
        tags.append({'name': name, 'url': url, 'slug': slug,
                     'wordpress_tag_id': int(explicit_id) if explicit_id.isdigit() else None})
    if len(tags) > MAX_VERIFIED_ACTORS_PER_DETAIL:
        raise SourceParseError(
            'excessive_actor_tags',
            f'详情页提取到异常过多的艺人标签（{len(tags)} 个），疑似站点模板变化',
        )
    # A single class ID and one unique tag can be paired without assuming that
    # class-list ordering matches anchor ordering on multi-performer pages.
    ids = _class_ids(main, 'tag-')
    if len(tags) == len(ids) == 1 and tags[0]['wordpress_tag_id'] is None:
        tags[0]['wordpress_tag_id'] = next(iter(ids))
    return tags


def parse_detail(html: str, *, requested_url: str, final_url: str | None = None,
                 base_url: str, aliases: str = '') -> dict:
    """Return main-work fields or raise SourceParseError before any field use."""
    code, requested = _detail_identity(requested_url, base_url=base_url, aliases=aliases)
    returned_code, final = _detail_identity(final_url or requested_url, base_url=base_url, aliases=aliases)
    if code.casefold() != returned_code.casefold():
        raise SourceParseError('detail_identity_conflict', '请求与返回详情不是同一作品')
    soup = BeautifulSoup(html or '', 'html.parser')
    head_urls = _head_urls(soup)
    for value in head_urls:
        found, _ = _detail_identity(value, base_url=base_url, aliases=aliases)
        if found.casefold() != code.casefold():
            raise SourceParseError('detail_identity_conflict', '页面 canonical/og:url 指向另一作品')
    main, template = _main_article(soup)
    bodies = [node for node in main.select('.entry-content') if _owned(node, main)]
    # Some verified current posts retain a nested legacy content wrapper.
    # It is part of the same body, while independent sibling bodies remain
    # ambiguous and cannot be consumed as one document.
    body_ids = {id(node) for node in bodies}
    bodies = [node for node in bodies if not any(id(parent) in body_ids for parent in node.parents)]
    if len(bodies) != 1:
        raise SourceParseError('missing_main_body', '无法确认唯一主作品正文')
    body = bodies[0]
    if not body.get_text(strip=True) and not body.select_one('img[src], img[data-src], a[href], video, iframe'):
        raise SourceParseError('empty_main_body', '主作品正文为空壳')
    post_id = _main_post_id(main, soup.body)
    headings = [node for node in main.select('.entry-header h1, h1.entry-title, .cao_entry_header header h1') if _owned(node, main)]
    headings = list({id(node): node for node in headings}.values())
    if len(headings) > 1:
        raise SourceParseError('ambiguous_title', '主作品存在多个详情标题')
    title = headings[0].get_text(' ', strip=True) if headings else ''
    title_source = 'main-heading' if title else 'og:title'
    if not title:
        title = _SITE_TITLE_SUFFIX_RE.sub('', _meta(soup, 'og:title')).strip()
    if not title or title.casefold() == code.casefold():
        raise SourceParseError('missing_title', '缺少真实作品标题')
    cover = _cover(_meta(soup, 'og:image'), final)
    cover_source = 'og:image' if cover else ''
    if not cover:
        for image in body.select('img'):
            if not _owned(image, main):
                continue
            for value in (image.get('data-src'), image.get('src')):
                cover = _cover(value, final)
                if cover:
                    break
            if cover:
                cover_source = 'main-body-image'
                break
    srcset_origin = _lead_srcset_origin(body, main, cover, base_url=base_url, final_url=final)
    if srcset_origin:
        cover, cover_source = srcset_origin, 'main-lead-srcset-origin'
    times = [node for node in main.select('.entry-header time[datetime], .cao_entry_header time[datetime], time.entry-date[datetime]') if _owned(node, main)]
    published = str(times[0].get('datetime', '')).strip() if times else ''
    if published:
        try:
            datetime.fromisoformat(published.replace('Z', '+00:00'))
        except ValueError:
            published = ''
    studios = []
    for node in main.select('span.meta-category'):
        if not _owned(node, main):
            continue
        names = [anchor.get_text(' ', strip=True) for anchor in node.select('a')]
        for name in names or [node.get_text(' ', strip=True)]:
            if name and name not in studios:
                studios.append(name)
    category_slugs = list(dict.fromkeys(str(token)[9:] for token in main.get('class', [])
                                        if str(token).startswith('category-') and str(token)[9:]))
    raw_tags = _tag_candidates(main, base_url=base_url, aliases=aliases)
    warnings = []
    if not head_urls:
        warnings.append('missing_canonical')
    if not cover:
        warnings.append('missing_cover')
    if not published:
        warnings.append('missing_publish_time')
    if not raw_tags:
        warnings.append('missing_actor_tags')
    identity = {'requested_url': requested, 'final_url': final,
                'canonical_url': _detail_identity(head_urls[0], base_url=base_url, aliases=aliases)[1] if head_urls else '',
                'code': code, 'post_id': post_id, 'main_article_count': 1,
                'template': template, 'verified': True}
    return {'status': 'valid', 'parser_version': PARSER_VERSION, 'code': code,
            'title': title, 'cover_url': cover, 'publish_time': published,
            'detail_url': requested, 'raw_actor_tags': raw_tags,
            'wordpress_tag_ids': sorted(_class_ids(main, 'tag-')),
            'studio_names': studios, 'category_slugs': category_slugs,
            'post_id': post_id, 'body_html': str(body), 'identity': identity,
            'field_sources': {'title': title_source, 'cover_url': cover_source,
                             'publish_time': 'main-header-time' if published else '',
                             'actor_tags': 'main-actor-tag-candidates',
                             'studio_names': 'main-meta-category' if studios else ''},
            'warnings': warnings}


def _archive_main(soup: BeautifulSoup, has_head_identity: bool) -> tuple[Tag, str]:
    current = soup.select('main.listing-main')
    if len(current) == 1:
        body_classes = set(soup.body.get('class', [])) if soup.body else set()
        if not has_head_identity and not ({'archive', 'tag'}.issubset(body_classes) and _class_ids(soup.body, 'tag-')):
            raise SourceParseError('unverified_archive_identity', '归档缺少 canonical 或页面级艺人标签身份')
        return current[0], 'resource-grid'
    if len(current) > 1:
        raise SourceParseError('ambiguous_archive_main', '归档包含多个主列表')
    body_classes = set(soup.body.get('class', [])) if soup.body else set()
    legacy = soup.select('main#main, main.site-main')
    unique = list({id(node): node for node in legacy}.values())
    if len(unique) == 1 and (has_head_identity or {'archive', 'tag'}.issubset(body_classes)):
        return unique[0], 'legacy-rule'
    raise SourceParseError('unrecognized_archive_template', '无法确认艺人归档主列表')


def parse_archive(html: str, *, requested_url: str, final_url: str | None = None,
                  base_url: str, aliases: str = '', expected_tag_url: str | None = None,
                  actor_tag_id: int | None = None) -> dict:
    """Parse ordered primary cards and only this archive's pagination."""
    slug, page, requested = _archive_identity(requested_url, base_url=base_url, aliases=aliases)
    final_slug, final_page, final = _archive_identity(final_url or requested_url, base_url=base_url, aliases=aliases)
    if (slug, page) != (final_slug, final_page):
        raise SourceParseError('archive_identity_conflict', '请求与返回归档标签或页码不一致')
    if expected_tag_url:
        expected_slug, _, _ = _archive_identity(expected_tag_url, base_url=base_url, aliases=aliases)
        if expected_slug != slug:
            raise SourceParseError('archive_identity_conflict', '归档不属于当前艺人来源标签')
    soup = BeautifulSoup(html or '', 'html.parser')
    head_urls = _head_urls(soup)
    for value in head_urls:
        found_slug, found_page, _ = _archive_identity(value, base_url=base_url, aliases=aliases)
        if (found_slug, found_page) != (slug, page):
            raise SourceParseError('archive_identity_conflict', '归档 canonical/og:url 的标签或页码不一致')
    tag_ids = _class_ids(soup.body, 'tag-')
    if len(tag_ids) > 1 or (actor_tag_id is not None and tag_ids and tag_ids != {int(actor_tag_id)}):
        raise SourceParseError('archive_tag_id_conflict', '页面艺人标签 ID 与当前来源不一致')
    main, template = _archive_main(soup, bool(head_urls))
    grids = [node for node in main.select('.resource-grid')
             if not node.find_parent(['aside', 'article'])]
    if len(grids) > 1:
        raise SourceParseError('ambiguous_archive_grid', '主归档包含多个作品列表')
    if grids:
        card_nodes = [node for node in grids[0].select('article.resource-card')
                      if node.find_parent(class_='resource-grid') is grids[0]]
        title_links = [(node, node.select_one('h2 a[href]')) for node in card_nodes]
    elif template == 'legacy-rule':
        title_links = [(node, node.select_one('a[href]')) for node in main.select('h2.entry-title, h3.entry-title, h2.post-title, h3.post-title')
                       if not node.find_parent(['aside'])]
    else:
        title_links = []
    cards = []
    seen = set()
    for node, link in title_links:
        if link is None:
            raise SourceParseError('invalid_archive_card', '主列表作品卡片缺详情链接')
        code, url = _detail_identity(link.get('href', ''), base_url=base_url, aliases=aliases)
        title = link.get_text(' ', strip=True)
        if not title:
            raise SourceParseError('invalid_archive_card', '主列表作品卡片缺标题')
        if code.casefold() in seen:
            continue
        seen.add(code.casefold())
        cards.append({'url': url, 'code': code, 'title': title,
                      'raw_actor_tags': _tag_candidates(node, base_url=base_url, aliases=aliases),
                      'wordpress_tag_ids': sorted(_class_ids(node, 'tag-'))})
    empty_nodes = [node for node in main.select('.no-results, .nothing-found')
                   if not node.find_parent('aside')]
    explicit_empty = not cards and bool(empty_nodes) and bool(head_urls or tag_ids)
    if not cards and not explicit_empty:
        raise SourceParseError('unrecognized_empty_archive', '无作品卡片且缺少可靠空归档证据')
    if cards and empty_nodes:
        raise SourceParseError('conflicting_empty_archive', '作品列表与空结果标记冲突')
    pagers = main.select('nav.pagination ul.page-numbers') or main.select('ul.page-numbers')
    if len(pagers) > 1:
        raise SourceParseError('ambiguous_pagination', '主归档包含多个分页导航')
    pages = {page}
    if pagers:
        pager = pagers[0]
        for node in pager.select('.current'):
            text = node.get_text(' ', strip=True)
            if text.isdigit() and int(text) != page:
                raise SourceParseError('pagination_identity_conflict', '分页当前页与请求不一致')
        for anchor in pager.select('a[href]'):
            linked_slug, linked_page, _ = _archive_identity(anchor.get('href', ''), base_url=base_url, aliases=aliases)
            if linked_slug != slug:
                raise SourceParseError('pagination_identity_conflict', '分页链接指向另一艺人归档')
            text = anchor.get_text(' ', strip=True)
            if text.isdigit() and int(text) != linked_page:
                raise SourceParseError('pagination_identity_conflict', '分页文字与链接页码不一致')
            pages.add(linked_page)
    last_page = max(pages)
    if explicit_empty and (page != 1 or last_page != 1):
        raise SourceParseError('invalid_empty_archive_page', '多页归档不能由空页确认完整')
    fingerprint = hashlib.sha256('\n'.join(card['url'] for card in cards).encode()).hexdigest()
    return {'status': 'valid', 'parser_version': PARSER_VERSION, 'cards': cards,
            'page_number': page, 'last_page': last_page,
            'next_page': page + 1 if page < last_page else None,
            'explicit_empty': explicit_empty, 'fingerprint': fingerprint,
            'identity': {'requested_url': requested, 'final_url': final,
                         'canonical_url': _archive_identity(head_urls[0], base_url=base_url, aliases=aliases)[2] if head_urls else '',
                         'tag_slug': slug, 'wordpress_tag_id': next(iter(tag_ids), None),
                         'page_number': page, 'template': template, 'verified': True},
            'warnings': [] if head_urls else ['missing_canonical']}
