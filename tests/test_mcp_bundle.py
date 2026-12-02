"""MCP additions remain installable in source releases without local secrets."""
import unittest

from scripts.create_source_bundle import ROOT, check_file, source_files


class MCPBundleTests(unittest.TestCase):
    def test_bundle_includes_adapter_dependency_skill_and_guide(self):
        paths = {path.relative_to(ROOT).as_posix() for path in source_files()}
        for name in ("cnmuse_mcp.py", "requirements-mcp.txt", ".mcp.env.example", "docs/mcp.md",
                     "docs/mcp-codex.example.toml",
                     ".agents/skills/cnmuse/SKILL.md", ".agents/skills/cnmuse/agents/openai.yaml",
                     "tests/fixtures/cnmuse_mcp_evaluation.xml"):
            self.assertIn(name, paths)
        self.assertNotIn(".mcp.env", paths)
        self.assertFalse(any(name.startswith(".venv-mcp/") for name in paths))
        self.assertFalse(any(name.startswith(".agents/skills/animate/") for name in paths))
        check_file(ROOT / ".mcp.env.example", [])
