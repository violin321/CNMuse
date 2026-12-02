"""Explicit, fail-closed v2 layouts. Stable legacy IDs keep caches/reviews intact."""
import re
from urllib.parse import urljoin, urlsplit, parse_qsl

def entity_id(path, kind):
    match = re.fullmatch(r'/'+kind+r'/(?:id-([a-zA-Z0-9]{1,48})\.html|([a-zA-Z0-9]{1,48}))', path)
    return (match.group(1) or match.group(2)) if match else None

def canonical_entity(url, kind):
    p = urlsplit(url)
    ident = entity_id(p.path, kind)
    if p.scheme != 'https' or p.netloc != 'xchina.co' or p.query or p.fragment or not ident:
        raise ValueError('外部资料链接不在允许范围')
    return f'https://xchina.co/{kind}/id-{ident}.html'

def page_number(url):
    p = urlsplit(url)
    if not re.fullmatch(r'/video-person/[1-9][0-9]*', p.path): return None
    if not p.query: return 1
    fields = parse_qsl(p.query, keep_blank_values=True)
    if len(fields) != 1 or fields[0][0] != 'page' or not re.fullmatch(r'[1-9][0-9]*', fields[0][1]): return None
    return int(fields[0][1])

def canonical_url(soup):
    tag = soup.select_one('link[rel="canonical"][href]')
    return str(tag['href']) if tag else ''

def is_v2(soup, kind):
    path = urlsplit(getattr(soup, '_xchina_final_url', '') or canonical_url(soup)).path
    return bool(re.fullmatch(r'/video-person/[1-9][0-9]*', path)) if kind == 'listing' else bool(re.fullmatch(r'/'+kind+r'/[a-zA-Z0-9]{1,48}', path))

def profile(soup, model_url):
    from app.xchina_client import XChinaError, validate_avatar_url
    url = getattr(soup, '_xchina_final_url', '') or canonical_url(soup)
    if canonical_entity(url, 'model') != canonical_entity(model_url, 'model'):
        raise XChinaError('资料页身份不一致，未覆盖旧资料')
    card = soup.select_one('main > section.card')
    h = card.select_one('h1') if card else None
    image = card.select_one('img[src]') if card else None
    if not h or not h.get_text(strip=True) or not image:
        raise XChinaError('新版艺人资料结构无法识别，未覆盖旧资料')
    avatar = urljoin(url, image['src']); validate_avatar_url(avatar)
    return {'name': h.get_text(' ',strip=True)[:100], 'description':'',
            'tags': [s.get_text(' ',strip=True)[:40] for s in card.select('span.rounded')][:15],
            'avatar_source_url': avatar}

def listing(soup, model_url, page, expected_name=None):
    from app.xchina_client import XChinaError, MAX_PAGES, explicit_code
    url = getattr(soup, '_xchina_final_url', '') or canonical_url(soup)
    p = urlsplit(url)
    if p.scheme != 'https' or p.netloc != 'xchina.co' or p.fragment or page_number(url) != page:
        raise XChinaError('新版作品分页跳转不一致，未使用该结果')
    main = soup.select_one('main'); h = main.select_one('h1') if main else None
    total = re.search(r'共\s*(\d+)\s*部', h.get_text(' ',strip=True) if h else '')
    if not total: raise XChinaError('新版作品列表缺少总数，完整性无法确认')
    name = ''.join(str(t) for t in h.find_all(string=True,recursive=False)).strip()
    if expected_name is not None and name != expected_name:
        raise XChinaError('作品列表艺人身份不一致，未覆盖旧核查')
    cards = main.select('div.grid > a.group[href]'); works = {}
    for card in cards:
        title = card.select_one('.line-clamp-2')
        if not title or not title.get_text(strip=True): raise XChinaError('新版作品卡片不完整')
        try: work_url = canonical_entity(urljoin(url,card['href']), 'video')
        except ValueError as exc: raise XChinaError('新版作品链接异常') from exc
        text = title.get_text(' ',strip=True)[:500]
        works[work_url] = {'url':work_url,'title':text,'code':explicit_code(text)}
    if not works or len(works) != len(cards): raise XChinaError('新版作品为空或重复，未覆盖旧核查')
    # Only verified page links are pagination. Sorting chips are never pages.
    pagers = main.select('nav[aria-label*="分页"], nav[aria-label*="Pagination"]')
    pages = {page}; current = set()
    for pager in pagers:
        for a in pager.select('a[href]'):
            link = urljoin(url, a['href']); n = page_number(link)
            if urlsplit(link).scheme != 'https' or urlsplit(link).netloc != 'xchina.co' or urlsplit(link).fragment or urlsplit(link).path != p.path or not n or n > MAX_PAGES:
                raise XChinaError('新版分页链接无法识别')
            pages.add(n)
            if a.get('aria-current') == 'page': current.add(n)
    total_count = int(total.group(1))
    single = page == 1 and len(works) == total_count and not pagers
    confirmed = single or bool(pagers and current == {page} and (page==max(pages) or page+1 in pages))
    return {'works':list(works.values()),'pagination_confirmed':confirmed,
            'total_pages':max(pages) if confirmed else None,'source_total':total_count,'layout':'v2',
            'next_url':f'https://xchina.co{p.path}?page={page+1}' if confirmed and max(pages)>page and page+1 in pages else None}

def search(soup, query):
    from app.xchina_client import XChinaError, _name_key, _search_avatar_url, MAX_SEARCH_RESULTS
    main = soup.select_one('main'); field = main.select_one('form[action="/search"] input[name="q"]') if main else None
    if not field or field.get('value','').strip() != query:
        raise XChinaError('新版搜索未确认关键词，未使用推荐目录')
    candidates = {}; sections = main.select('section'); headings = main.select('h1')
    if not headings: raise XChinaError('新版搜索结构无法识别')
    for section in sections:
        h = section.select_one('h2.section-title')
        if not h or not any(x in h.get_text() for x in ('模特','女优','摄影师')): continue
        for card in section.select('a.group[href]'):
            try: url = canonical_entity(urljoin('https://xchina.co/',card['href']), 'model')
            except ValueError as exc: raise XChinaError('新版艺人搜索链接异常') from exc
            name_tag = card.select_one('.font-medium')
            name = name_tag.get_text(' ',strip=True) if name_tag else ''
            if not name or len(name)>100: raise XChinaError('新版艺人搜索卡片不完整')
            key,needle = _name_key(name),_name_key(query)
            candidates[url]={'url':url,'name':name,'match':'exact' if key==needle else 'partial' if needle in key else 'source','avatar_source_url':_search_avatar_url(card)}
    if not candidates and not re.search(r'(?:0\s*(?:条|个)|没有|未找到|无结果)', main.get_text(' ',strip=True)):
        raise XChinaError('新版艺人搜索分区缺失，不能判断无结果')
    rows = sorted(candidates.values(),key=lambda c:({'exact':0,'partial':1,'source':2}[c['match']],c['name']))
    return {'query':query,'candidates':rows[:MAX_SEARCH_RESULTS],'has_more':len(rows)>MAX_SEARCH_RESULTS}
