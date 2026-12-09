"""Per-process trimming switches for engines without a shared server: Claude Code and Junie."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents import junie_cli
from neoxider_agents.providers import get_provider

FAKE_JUNIE = r'''
import json, os, sys
with open(os.environ["FAKE_JUNIE_COUNT"], "a", encoding="utf-8") as out:
    out.write("x")
print(json.dumps({"models": [{"id": "junie-lite", "efforts": ["low", "high", "medium"]}]}))
'''


class ClaudeLeanTests(unittest.TestCase):
    def command(self, env, chat_only=False):
        provider = get_provider("claude")
        clean = {key: value for key, value in os.environ.items()
                 if not key.startswith("AGENT_CLAUDE_") and key != "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"}
        clean.update(env, AGENT_CLAUDE_BIN=sys.executable)
        with mock.patch.dict(os.environ, clean, clear=True):
            return provider.command("haiku", "", "D:/work", chat_only=chat_only)

    def test_switch_off_keeps_the_historical_argv(self):
        argv, env = self.command({})
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertNotIn("--setting-sources", argv)
        self.assertEqual(env, {"PYTHONIOENCODING": "utf-8"})

    def test_lean_drops_mcp_user_settings_and_hooks(self):
        argv, env = self.command({"AGENT_CLAUDE_LEAN": "1"})
        tail = argv[argv.index("--dangerously-skip-permissions") + 1:]
        self.assertEqual(tail[:8], ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                                    "--setting-sources", "project,local", "--settings", '{"disableAllHooks":true}',
                                    "--output-format"])
        self.assertNotIn("--disable-slash-commands", argv)
        self.assertEqual(env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"], "1")

    def test_max_also_disables_skills_and_overrides_apply(self):
        argv, env = self.command({"AGENT_CLAUDE_LEAN": "max", "AGENT_CLAUDE_MCP_CONFIG": "D:/mcp.json",
                                  "AGENT_CLAUDE_SETTING_SOURCES": "project", "AGENT_CLAUDE_KEEP_HOOKS": "1",
                                  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "0"})
        self.assertIn("--disable-slash-commands", argv)
        self.assertEqual(argv[argv.index("--mcp-config") + 1], "D:/mcp.json")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "project")
        self.assertNotIn("--settings", argv)
        self.assertNotIn("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", env)

    def test_chat_only_is_untouched_by_the_switch(self):
        lean, _ = self.command({"AGENT_CLAUDE_LEAN": "1"}, chat_only=True)
        plain, _ = self.command({}, chat_only=True)
        self.assertEqual(lean, plain)


class JunieLeanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="junie-lean-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.script = self.folder / "fake_junie.py"
        self.script.write_text(FAKE_JUNIE, encoding="utf-8")
        self.count = self.folder / "count.txt"
        self.base = [sys.executable, str(self.script)]

    def env(self, **extra):
        env = {key: value for key, value in os.environ.items()
               if key not in ("AGENT_JUNIE_LEAN", "AGENT_JUNIE_JVM_OPTS", "JAVA_TOOL_OPTIONS")}
        env.update(AGENT_CLI_LOGS=str(self.folder / "logs"), FAKE_JUNIE_COUNT=str(self.count))
        env.update(extra)
        return env

    def calls(self):
        return len(self.count.read_text(encoding="utf-8")) if self.count.exists() else 0

    def test_jvm_options_off_lean_and_explicit(self):
        self.assertEqual(junie_cli.junie_env(self.env())["JAVA_TOOL_OPTIONS"], junie_cli.UTF8_OPTIONS)
        lean = junie_cli.junie_env(self.env(AGENT_JUNIE_LEAN="1"))["JAVA_TOOL_OPTIONS"]
        self.assertIn("-Xmx512m", lean)
        self.assertIn("-XX:+UseSerialGC", lean)
        self.assertIn("stdout.encoding=UTF-8", lean)
        explicit = junie_cli.junie_env(self.env(AGENT_JUNIE_LEAN="1", AGENT_JUNIE_JVM_OPTS="-Xmx1g"))
        self.assertIn("-Xmx1g", explicit["JAVA_TOOL_OPTIONS"])
        self.assertNotIn("-Xmx512m", explicit["JAVA_TOOL_OPTIONS"])
        again = junie_cli.junie_env(self.env(AGENT_JUNIE_LEAN="1", JAVA_TOOL_OPTIONS=lean))["JAVA_TOOL_OPTIONS"]
        self.assertEqual(again, lean)

    def test_model_list_is_cached_only_with_the_switch(self):
        env = self.env()
        self.assertEqual(junie_cli.max_effort(self.base, "junie-lite", env), "high")
        self.assertEqual(junie_cli.max_effort(self.base, "junie-lite", env), "high")
        self.assertEqual(self.calls(), 2)
        env = self.env(AGENT_JUNIE_LEAN="1")
        self.assertEqual(junie_cli.max_effort(self.base, "junie-lite", env), "high")
        self.assertEqual(junie_cli.max_effort(self.base, "junie-lite", env), "high")
        self.assertEqual(self.calls(), 3)
        cache = junie_cli.models_cache_path(self.base, env)
        self.assertTrue(cache.is_file())
        old = time.time() - 90000
        os.utime(str(cache), (old, old))
        self.assertEqual(junie_cli.max_effort(self.base, "junie-lite", env), "high")
        self.assertEqual(self.calls(), 4)

    def test_lean_turns_skip_default_mcp_servers(self):
        self.assertEqual(junie_cli.lean_flags(self.env()), [])
        self.assertEqual(junie_cli.lean_flags(self.env(AGENT_JUNIE_LEAN="1")), ["--mcp-default-locations=false"])
        self.assertEqual(junie_cli.lean_flags(self.env(AGENT_JUNIE_LEAN="1", AGENT_JUNIE_KEEP_MCP="1")), [])

    def test_failed_model_list_is_not_cached(self):
        self.script.write_text("print('not json')\n", encoding="utf-8")
        env = self.env(AGENT_JUNIE_LEAN="1")
        self.assertEqual(junie_cli.max_effort(self.base, "junie-lite", env), "")
        self.assertFalse(junie_cli.models_cache_path(self.base, env).exists())


if __name__ == "__main__":
    unittest.main()
