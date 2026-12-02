#!/usr/bin/env python3
"""Probe one linked actor's xChina pages without saving, scraping, or submitting tasks.

Run from the project root: python -m scripts.probe_xchina_flaresolverr …
"""
import argparse
import json
import os

from app.xchina_flaresolverr_probe import probe_actor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_url", help="Previously verified xChina /model/id-….html URL")
    parser.add_argument("--endpoint", default=os.getenv("FLARESOLVERR_URL", "http://flaresolverr:8191/v1"))
    args = parser.parse_args()
    result = probe_actor(args.endpoint, args.model_url)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["profile"]["ok"] and result["listing"]["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
