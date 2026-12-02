"""Read-only connectivity diagnostic. Never implies a complete inventory."""
import requests  # Kept as a patch point for existing diagnostic tests.
from app.xchina_client import (
    MAX_HTML_BYTES, MAX_TIMEOUT_MS, MODEL_PATH, XChinaError as ProbeError,
    fetch_page, probe_urls,
)


def probe_page(endpoint: str, url: str) -> dict:
    soup = fetch_page(endpoint, url)
    title = soup.title.get_text(' ', strip=True)[:100] if soup.title else ''
    links = {a.get('href', '') for a in soup.select('a[href*="/video/id-"]')}
    return {'http_status': 200, 'title': title, 'visible_video_links': len(links)}


def probe_actor(endpoint: str, model_url: str) -> dict:
    profile_url, listing_url = probe_urls(model_url)
    result = {'profile': None, 'listing': None, 'complete': False}
    for key, url in (('profile', profile_url), ('listing', listing_url)):
        try:
            result[key] = {'ok': True, **probe_page(endpoint, url)}
        except ProbeError as exc:
            result[key] = {'ok': False, 'error': str(exc)}
    return result
