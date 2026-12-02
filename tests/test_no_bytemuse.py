"""The distributable no longer boots or calls the retired magnet service."""

import unittest
from pathlib import Path

from app.api import app
from app.database import DEFAULT_SETTINGS


ROOT = Path(__file__).resolve().parent.parent


class NoByteMuseIntegrationTests(unittest.TestCase):
    def test_legacy_settings_are_not_active_defaults(self):
        self.assertFalse(any(key.startswith('byte_muse_') for key in DEFAULT_SETTINGS))

    def test_legacy_routes_are_not_exposed(self):
        # Included APIRouters may be lazy router nodes, not path-bearing routes.
        # Check the resolved API surface, including nested routers.
        paths = app.openapi()['paths']
        self.assertIn('/api/workbench', paths)
        self.assertFalse(any('byte-muse' in path for path in paths))

    def test_compose_does_not_start_external_magnet_search(self):
        compose = (ROOT / 'docker-compose.yml').read_text(encoding='utf-8')
        self.assertNotIn('byte-muse:', compose)
        self.assertNotIn('BYTE_MUSE_URL=', compose)

    def test_scraper_does_not_import_search_client(self):
        scraper = (ROOT / 'app' / 'scraper.py').read_text(encoding='utf-8')
        self.assertNotIn('ByteMuseClient', scraper)
