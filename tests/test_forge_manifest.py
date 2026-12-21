"""Forge app scaffold stays in sync with the Python MCP tools.

Parses forge-app/manifest.yml as text (no YAML dependency, matching
the project's zero-dependency rule) and checks the rovo:mcp contract
from Atlassian's official module reference: one rovo:mcp module whose
``tools`` list action keys, every action wired to a function handler
exported from src/index.js, scalar-only inputs, and the app.rovo
metadata limits (tag <= 8, description <= 100, keywords <= 50 total).
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FORGE = ROOT / "forge-app"

# Forge action key -> Python MCP tool it mirrors.
EXPECTED = {
    "remember": "memory_write",
    "recall": "memory_read",
    "search-memories": "memory_search",
    "list-memories": "memory_list",
    "forget": "memory_delete",
    "memory-history": "memory_history",
    "rollback-memory": "memory_rollback",
    "memory-stats": "memory_stats",
    "export-memories": "memory_export",
}


def manifest_text():
    return (FORGE / "manifest.yml").read_text()


class ForgeManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = manifest_text()
        cls.index_js = (FORGE / "src" / "index.js").read_text()

    def test_rovo_mcp_module_lists_nine_tools(self):
        self.assertEqual(self.manifest.count("rovo:mcp:"), 1)
        tools_block = re.search(
            r"rovo:mcp:\n\s+- key: ([\w-]+)\n\s+name: (.+)\n\s+tools:\n"
            r"((?:\s+- [\w-]+\n)+)", self.manifest)
        self.assertIsNotNone(tools_block)
        self.assertLessEqual(len(tools_block.group(2).strip()), 30)
        tools = re.findall(r"- ([\w-]+)", tools_block.group(3))
        self.assertEqual(tools, list(EXPECTED))
        self.assertTrue(all(len(t) < 64 for t in tools))

    def test_every_tool_is_an_action_with_a_handler(self):
        action_keys = re.findall(r"^    - key: ([\w-]+)$", self.manifest,
                                 re.MULTILINE)
        for key in EXPECTED:
            self.assertIn(key, action_keys)
        handlers = re.findall(r"handler: index\.(\w+)", self.manifest)
        self.assertEqual(len(handlers), 9)
        for handler in handlers:
            self.assertIn(f"export const {handler} =", self.index_js)
        # Each action description names the Python tool it maps to.
        for python_tool in EXPECTED.values():
            self.assertIn(python_tool, self.manifest)

    def test_action_verbs_and_scalar_inputs(self):
        verbs = re.findall(r"actionVerb: (\w+)", self.manifest)
        self.assertEqual(len(verbs), 9)
        self.assertTrue(set(verbs) <=
                        {"GET", "CREATE", "UPDATE", "DELETE", "TRIGGER"})
        input_types = re.findall(r"^\s+type: (\w+)$",
                                 self.manifest, re.MULTILINE)
        self.assertTrue(input_types)
        self.assertTrue(set(input_types) <=
                        {"string", "integer", "number", "boolean"})

    def test_app_rovo_metadata_limits_and_scope(self):
        rovo = re.search(
            r"rovo:\n\s+tag: (\S+)\n\s+description: (.+)\n"
            r"\s+keywords:\n((?:\s+- .+\n)+)", self.manifest)
        self.assertIsNotNone(rovo)
        self.assertLessEqual(len(rovo.group(1)), 8)
        self.assertLessEqual(len(rovo.group(2).strip()), 100)
        keywords = re.findall(r"- (.+)", rovo.group(3))
        self.assertLessEqual(sum(len(k.strip()) for k in keywords), 50)
        self.assertIn("- storage:app", self.manifest)

    def test_no_invented_app_id(self):
        # `forge register` writes the real ID; a committed placeholder
        # ID would point installs at somebody else's app.
        self.assertNotRegex(self.manifest, r"ari:cloud:ecosystem::app/[0-9a-f-]{36}")


if __name__ == "__main__":
    unittest.main()
