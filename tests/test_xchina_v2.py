"""Sanitized October 14 source layouts: IDs/routes retained, no ads/scripts."""
from pathlib import Path
from bs4 import BeautifulSoup
from app.xchina_client import parse_profile, parse_listing, parse_search, probe_urls
from app.xchina_screenshots import _screenshot_source
from app.xchina_client import XChinaError
import pytest
ROOT = Path(__file__).parent / 'fixtures/xchina_v2'
URL = 'https://xchina.co/model/id-6421381e638cb.html'
def page(name): return BeautifulSoup((ROOT/(name+'.html')).read_text(), 'html.parser')
def test_new_profile_preserves_identity():
    assert probe_urls('https://xchina.co/model/6421381e638cb')[0] == URL
    assert parse_profile(page('profile'), URL)['name'] == '测试艺人'
def test_new_listing_stable_work_urls():
    parsed = parse_listing(page('listing'), URL, 1)
    assert len(parsed['works']) == 2
    assert parsed['works'][0]['url'] == 'https://xchina.co/video/id-6acb7d52ce392.html'
    assert parsed['pagination_confirmed'] and parsed['total_pages'] == 1
def test_new_search_profile_section_only():
    result = parse_search(page('search'), '测试艺人')
    assert len(result['candidates']) == 1
    assert result['candidates'][0]['url'] == URL
def test_missing_screenshots_never_use_recommendation_covers():
    with pytest.raises(XChinaError) as e: _screenshot_source(page('video'), '6a2db4eb9718f')
    assert e.value.code == 'not_provided'

def test_changed_identity_and_sorting_are_never_pagination():
    soup=page('listing')
    with pytest.raises(XChinaError):parse_listing(soup,URL,2)
    with pytest.raises(XChinaError):parse_listing(soup,URL,1,'不同艺人')
    soup.select_one('h1 span').string='共 200 部'
    assert not parse_listing(soup,URL,1)['pagination_confirmed']

def test_verified_pagination_and_malicious_page_link():
    soup=page('listing');soup.select_one('h1 span').string='共 4 部'
    soup.main.append(BeautifulSoup('<nav aria-label="分页"><a aria-current="page" href="/video-person/82">1</a><a href="/video-person/82?page=2">2</a></nav>','html.parser'))
    parsed=parse_listing(soup,URL,1)
    assert parsed['total_pages']==2 and parsed['next_url']=='https://xchina.co/video-person/82?page=2'
    soup.select_one('nav[aria-label="分页"] a:last-child')['href']='https://evil.test/video-person/82?page=2'
    with pytest.raises(XChinaError):parse_listing(soup,URL,1)

def test_new_redirects_same_id_only_and_legacy_page2_cannot_reset_to1():
    import json
    from unittest.mock import patch
    from app.xchina_client import fetch_page
    class Reply:
        status_code=200
        def __enter__(self):return self
        def __exit__(self,*a):pass
        def iter_content(self,**kw):yield json.dumps(payload).encode()
    payload={'status':'ok','solution':{'status':200,'url':'https://xchina.co/model/6421381e638cb','response':str(page('profile'))}}
    with patch('app.xchina_client.requests.post',return_value=Reply()):
        assert parse_profile(fetch_page('http://flaresolverr:8191/v1',URL),URL)['name']=='测试艺人'
        payload['solution']['url']='https://xchina.co/model/other'
        with pytest.raises(XChinaError):fetch_page('http://flaresolverr:8191/v1',URL)
        payload['solution'].update(url='https://xchina.co/video-person/82',response=str(page('listing')))
        with pytest.raises(XChinaError):fetch_page('http://flaresolverr:8191/v1','https://xchina.co/videos/model-6421381e638cb/2.html')
