"""Recognized source documents for business-boundary regression fixtures."""
from html import escape
from urllib.parse import urlsplit

from app.source_parser import parse_detail
from app.source_metadata import resolve_detail_terms, save_detail_cache


def archive_html(tag_url, detail_url, title='测试影片'):
    return f'''<html><head><link rel="canonical" href="{escape(tag_url)}"></head>
    <body class="archive tag"><main class="listing-main"><div class="resource-grid">
    <article class="resource-card"><h2><a href="{escape(detail_url)}">{escape(title)}</a></h2>
    </article></div></main></body></html>'''


def detail_html(detail_url, actors, magnet='', title='测试影片', category='', date='2026-10-01'):
    tags = ''.join(f'<a href="{escape(url)}">{escape(name)}</a>' for name, url in actors)
    classes = f'category-{category}' if category else ''
    return f'''<html><head><link rel="canonical" href="{escape(detail_url)}"></head>
    <body class="single postid-123"><article class="entry post-123 {classes}">
    <header class="entry-header"><h1>{escape(title)}</h1><div class="card-meta">{tags}
    <time datetime="{escape(date)}T00:00:00+08:00"></time></div></header>
    <div class="entry-content"><a href="{escape(magnet)}">资源</a></div></article></body></html>'''


def seed_cache(conn, video_id, actors):
    row = conn.execute('SELECT * FROM videos WHERE id=?', (video_id,)).fetchone()
    base = '{0.scheme}://{0.netloc}'.format(urlsplit(row['detail_url']))
    parsed = parse_detail(detail_html(row['detail_url'], actors, title=row['title'], date=row['publish_time']),
                          requested_url=row['detail_url'], base_url=base)
    parsed = resolve_detail_terms(conn, parsed, base_url=base)
    # Production fetch_video_detail stores the source calendar date.
    parsed['publish_time'] = row['publish_time'] or ''
    save_detail_cache(conn, video_id, parsed)
