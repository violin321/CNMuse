"""Single source of truth for the CNMuse application release metadata.

Docker deployments can override these values through environment variables, in
alongside the Compose environment. Keeping the runtime metadata in one small
module prevents the UI, health endpoint and
FastAPI/OpenAPI metadata from drifting apart.
"""
from __future__ import annotations

import os


DEFAULT_VERSION = "1.16.30"
APP_VERSION = (os.getenv("CNMUSE_VERSION") or DEFAULT_VERSION).strip() or DEFAULT_VERSION
RELEASE_CHANNEL = (os.getenv("CNMUSE_RELEASE_CHANNEL") or "stable").strip() or "stable"
BUILD_ID = (os.getenv("CNMUSE_BUILD") or "source").strip() or "source"


def version_info() -> dict[str, str]:
    return {
        "name": "CNMuse",
        "version": APP_VERSION,
        "channel": RELEASE_CHANNEL,
        "build": BUILD_ID,
    }
