"""Safe Kodi/Emby movie NFO generation."""
from __future__ import annotations

import xml.etree.ElementTree as ET


def build_movie_nfo(*, title: str, code: str, actor: str = "", cover_url: str = "",
                    publish_time: str = "", category: str = "") -> str:
    rel_date = (publish_time or "").split("T", 1)[0]
    root = ET.Element("movie")
    fields = (
        ("title", title),
        ("originaltitle", title),
        ("sorttitle", code),
        ("num", code),
        ("release", rel_date),
        ("premiered", rel_date),
        ("year", rel_date[:4] if rel_date else ""),
        ("studio", category or "国产传媒"),
        ("genre", category or "国产传媒"),
    )
    for tag, value in fields:
        ET.SubElement(root, tag).text = value or ""
    actor_node = ET.SubElement(root, "actor")
    ET.SubElement(actor_node, "name").text = actor or "未知演员"
    ET.SubElement(actor_node, "type").text = "Actor"
    ET.SubElement(root, "poster").text = cover_url or ""
    ET.SubElement(root, "thumb").text = cover_url or ""
    ET.indent(root, space="  ")
    body = ET.tostring(root, encoding="unicode", short_empty_elements=False)
    return '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n' + body + "\n"
