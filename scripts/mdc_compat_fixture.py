"""Synthetic legacy Madouqu HTTP fixture for an isolated MDC-NG experiment.

This is not a production compatibility gateway. It fetches no external pages and
serves no real metadata or media. Run it only on an isolated test network.
"""
from __future__ import annotations

import argparse
import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import struct
import threading
import time
from urllib.parse import parse_qs, urlsplit
import zlib


WORKS = {
    "tx900001": {
        "number": "TX-900001", "title": "Synthetic Compatibility Fixture A",
        "actor": "Fixture Actor A", "studio": "Fixture Studio A", "date": "2026-11-01",
    },
    "tx900002": {
        "number": "TX-900002", "title": "Synthetic Compatibility Fixture B",
        "actor": "Fixture Actor B", "studio": "Fixture Studio B", "date": "2026-11-02",
    },
}


def test_png(width: int = 900, height: int = 1200, color=(72, 110, 154)) -> bytes:
    """Generate a deterministic decodable image without imaging dependencies."""
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))
    pixels = b"".join(b"\0" + bytes(color) * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")


def detail_html(slug: str, base_url: str) -> str:
    work = WORKS[slug]
    h = html.escape
    detail = f"{base_url}/video/{slug}/"
    cover = f"{base_url}/wp-content/uploads/2026/11/{slug}.png"
    post_id = slug[2:]
    return f"""<!doctype html><html><head><meta charset="utf-8">
<link rel="canonical" href="{h(detail)}"><meta property="og:url" content="{h(detail)}">
<meta property="og:title" content="{h(work['title'])}"><meta property="og:image" content="{h(cover)}">
</head><body class="single postid-{post_id}"><article class="entry post-{post_id}">
<div class="cao_entry_header"><header><h1>{h(work['title'])}</h1>
<span class="meta-category"><a href="{base_url}/gccm/fixture/">{h(work['studio'])}</a></span>
<time datetime="{work['date']}T00:00:00+08:00">{work['date']}</time></header></div>
<div class="entry-content u-text-format u-clearfix">
<p>番號：{h(work['number'])}</p><p>片名：{h(work['title'])}</p>
<p>女郎：{h(work['actor'])}</p><p><img src="{h(cover)}" alt="Synthetic cover"></p>
</div></article></body></html>"""


def search_html(number: str, base_url: str) -> str:
    slug = next((s for s, row in WORKS.items() if row["number"] == number), None)
    if slug is None:
        return '<html><body class="search search-no-results"><p>No results found</p></body></html>'
    row = WORKS[slug]
    link = f"{base_url}/video/{slug}/"
    return f"""<!doctype html><html><head><meta charset="utf-8"></head>
<body class="search search-results"><main><div class="row posts-wrapper">
<article class="post"><div class="entry-wrapper"><h2 class="entry-title"><a href="{link}">{html.escape(row['title'])}</a></h2></div>
<a class="entry-media" href="{link}"><img src="{base_url}/wp-content/uploads/2026/11/{slug}.png"></a></article>
</div></main></body></html>"""


class FixtureServer(ThreadingHTTPServer):
    def __init__(self, address, *, public_base: str, log_path: Path | None = None, search_redirect=False):
        self.public_base = public_base.rstrip("/")
        self.log_path = log_path
        self.requests = []
        self.record_lock = threading.Lock()
        self.search_redirect = search_redirect
        super().__init__(address, FixtureHandler)

    def record(self, method: str, path: str):
        row = {"method": method, "path": path, "at": time.time()}
        with self.record_lock:
            self.requests.append(row)
            if self.log_path:
                with self.log_path.open("a") as stream:
                    stream.write(json.dumps(row) + "\n")


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        self.server.record(self.command, self.path)
        parsed = urlsplit(self.path)
        status, kind, payload = 404, "text/plain", b"Unknown fixture path"
        if parsed.path == "/_requests":
            status, kind, payload = 200, "application/json", json.dumps(self.server.requests).encode()
        elif parsed.path == "/" and "s" in parse_qs(parsed.query):
            number = parse_qs(parsed.query)["s"][0]
            slug = next((s for s, row in WORKS.items() if row["number"] == number), None)
            if self.server.search_redirect and slug:
                self.send_response(302)
                self.send_header("Location", f"{self.server.public_base}/video/{slug}/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status, kind = 200, "text/html; charset=utf-8"
            payload = search_html(number, self.server.public_base).encode()
        elif parsed.path.startswith("/video/") and parsed.path.strip("/").split("/")[-1] in WORKS:
            slug = parsed.path.strip("/").split("/")[-1]
            status, kind, payload = 200, "text/html; charset=utf-8", detail_html(slug, self.server.public_base).encode()
        elif parsed.path.startswith("/wp-content/uploads/2026/11/") and parsed.path.rsplit("/", 1)[-1].removesuffix(".png") in WORKS:
            slug = parsed.path.rsplit("/", 1)[-1].removesuffix(".png")
            color = (72, 110, 154) if slug == "tx900001" else (154, 110, 72)
            status, kind, payload = 200, "image/png", test_png(color=color)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if not head:
            self.wfile.write(payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", default=8080, type=int)
    parser.add_argument("--public-base", required=True)
    parser.add_argument("--log", type=Path)
    parser.add_argument("--search-redirect", action="store_true")
    args = parser.parse_args()
    FixtureServer((args.bind, args.port), public_base=args.public_base, log_path=args.log,
                  search_redirect=args.search_redirect).serve_forever()


if __name__ == "__main__":
    main()
