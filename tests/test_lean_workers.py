"""Per-process trimming switches for engines without a shared server: Claude Code and Junie.

Lean never drops settings, permissions, hooks, plugins or skills; it only limits which MCP servers a worker
starts (an allowlist built from the user's own config) and, for Junie, caps the JVM.
"""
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
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claude-lean-")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.config = self.folder / "config"
        self.config.mkdir()
        self.work = self.folder / "work"
        self.work.mkdir()
        (self.config / ".claude.json").write_text(json.dumps({
            "mcpServers": {"unityMCP": {"type": "http", "url": "http://user/unity"},
                           "capability_hub": {"type": "stdio", "command": "node", "args": ["hub.js"],
                                              "env": {"HUB_TOKEN": "user-secret"}}},
            "projects": {self.work.as_posix(): {"mcpServers": {"localOnly": {"type": "http", "url": "http://local"}}},
                         "D:/elsewhere": {"mcpServers": {"foreign": {"type": "http", "url": "http://x"}}}}}),
            encoding="utf-8")
        (self.work / ".mcp.json").write_text(json.dumps({"mcpServers": {
            "unityMCP": {"type": "http", "url": "http://project/unity"},
            "playwright": {"type": "stdio", "command": "npx", "args": ["@playwright/mcp"]}}}), encoding="utf-8")

    def command(self, env, chat_only=False):
        provider = get_provider("claude")
        clean = {key: value for key, value in os.environ.items()
                 if not key.startswith("AGENT_CLAUDE_") and key != "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"}
        clean.update({"AGENT_CLAUDE_BIN": sys.executable, "CLAUDE_CONFIG_DIR": str(self.config),
                      "AGENT_CLI_LOGS": str(self.folder / "logs")})
        clean.update(env)
        with mock.patch.dict(os.environ, clean, clear=True):
            return provider.command("haiku", "", str(self.work), chat_only=chat_only)

    def test_switch_off_keeps_the_historical_argv(self):
        argv, env = self.command({})
        self.assertNotIn("--strict-mcp-config", argv)
        self.assertNotIn("--mcp-config", argv)
        self.assertEqual(env, {"PYTHONIOENCODING": "utf-8"})

    def test_lean_limits_only_mcp_and_keeps_settings_hooks_and_skills(self):
        argv, env = self.command({"AGENT_CLAUDE_LEAN": "1"})
        tail = argv[argv.index("--dangerously-skip-permissions") + 1:]
        self.assertEqual(tail[:4], ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--output-format"])
        for dropped in ("--setting-sources", "--settings", "--disable-slash-commands", "--bare"):
            self.assertNotIn(dropped, argv)
        # WHY no CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: it also removed tools, skills and slash commands.
        self.assertEqual(env, {"PYTHONIOENCODING": "utf-8"})

    def test_allowlist_keeps_named_servers_and_drops_the_rest(self):
        argv, _ = self.command({"AGENT_CLAUDE_LEAN": "1", "AGENT_CLAUDE_LEAN_MCP": "unityMCP, localOnly,playwright"})
        path = Path(argv[argv.index("--mcp-config") + 1])
        self.assertTrue(path.is_file())
        self.assertEqual(path.parent, self.folder / "logs" / "claude-mcp")
        servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
        self.assertEqual(sorted(servers), ["localOnly", "playwright", "unityMCP"])
        self.assertEqual(servers["unityMCP"]["url"], "http://project/unity")  # project scope beats user scope
        self.assertNotIn("capability_hub", servers)
        self.assertNotIn("user-secret", " ".join(argv))  # definitions travel in the file, not on argv
        again, _ = self.command({"AGENT_CLAUDE_LEAN": "1", "AGENT_CLAUDE_LEAN_MCP": "unityMCP,localOnly,playwright"})
        self.assertEqual(again[again.index("--mcp-config") + 1], str(path))  # content-addressed, reused

    def test_unknown_server_name_is_a_clear_error(self):
        with self.assertRaises(ValueError) as caught:
            self.command({"AGENT_CLAUDE_LEAN": "1", "AGENT_CLAUDE_LEAN_MCP": "unityMCP,foreign,nope"})
        message = str(caught.exception)
        self.assertIn("AGENT_CLAUDE_LEAN_MCP", message)
        self.assertIn("foreign, nope", message)
        self.assertIn("capability_hub, localOnly, playwright, unityMCP", message)

    def test_explicit_config_file_and_setting_sources_only_when_asked(self):
        argv, _ = self.command({"AGENT_CLAUDE_LEAN": "1", "AGENT_CLAUDE_MCP_CONFIG": "D:/mcp.json",
                                "AGENT_CLAUDE_LEAN_MCP": "nope", "AGENT_CLAUDE_SETTING_SOURCES": "user,project,local",
                                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "0"})
        self.assertEqual(argv[argv.index("--mcp-config") + 1], "D:/mcp.json")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "user,project,local")

    def test_chat_only_is_untouched_by_the_switch(self):
        lean, _ = self.command({"AGENT_CLAUDE_LEAN": "1", "AGENT_CLAUDE_LEAN_MCP": "unityMCP"}, chat_only=True)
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
        self.home = self.folder / "home"
        (self.home / ".junie" / "mcp").mkdir(parents=True)
        (self.home / ".junie" / "mcp" / "mcp.json").write_text(json.dumps({"mcpServers": {
            "capability_hub": {"command": "node", "args": ["hub.js"]},
            "unityMCP": {"url": "http://user/unity"}}}), encoding="utf-8")
        self.work = self.folder / "work"
        (self.work / ".junie" / "mcp").mkdir(parents=True)
        (self.work / ".junie" / "mcp" / "mcp.json").write_text(json.dumps({"mcpServers": {
            "unityMCP": {"url": "http://project/unity"}}}), encoding="utf-8")

    def env(self, **extra):
        env = {key: value for key, value in os.environ.items()
               if key not in ("AGENT_JUNIE_LEAN", "AGENT_JUNIE_JVM_OPTS", "JAVA_TOOL_OPTIONS", "AGENT_JUNIE_LEAN_MCP")}
        env.update(AGENT_CLI_LOGS=str(self.folder / "logs"), FAKE_JUNIE_COUNT=str(self.count),
                   USERPROFILE=str(self.home), HOME=str(self.home))
        env.update(extra)
        return env

    def calls(self):
        return len(self.count.read_text(encoding="utf-8")) if self.count.exists() else 0

    def test_jvm_options_off_lean_and_explicit(self):
        self.assertEqual(junie_cli.junie_env(self.env())["JAVA_TOOL_OPTIONS"], junie_cli.UTF8_OPTIONS)
        lean = junie_cli.junie_env(self.env(AGENT_JUNIE_LEAN="1"))["JAVA_TOOL_OPTIONS"]
        self.assertIn("-Xmx512m", lean)
        self.assertIn("-XX:+UseSerialGC", lean)
        self.assertNotIn("TieredStopAtLevel", lean)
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

    def test_failed_model_list_is_not_cached(self):
        self.script.write_text("print('not json')\n", encoding="utf-8")
        env = self.env(AGENT_JUNIE_LEAN="1")
        self.assertEqual(junie_cli.max_effort(self.base, "junie-lite", env), "")
        self.assertFalse(junie_cli.models_cache_path(self.base, env).exists())

    def test_lean_alone_keeps_every_mcp_server(self):
        self.assertEqual(junie_cli.mcp_flags(str(self.work), self.env()), [])
        self.assertEqual(junie_cli.mcp_flags(str(self.work), self.env(AGENT_JUNIE_LEAN="1")), [])

    def test_mcp_none_and_allowlist(self):
        self.assertEqual(junie_cli.mcp_flags(str(self.work), self.env(AGENT_JUNIE_LEAN_MCP="none")),
                         ["--mcp-default-locations=false"])
        flags = junie_cli.mcp_flags(str(self.work), self.env(AGENT_JUNIE_LEAN_MCP="unityMCP"))
        self.assertEqual(flags[0], "--mcp-default-locations=false")
        folder = Path(flags[1].split("=", 1)[1])
        servers = json.loads((folder / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]
        self.assertEqual(servers, {"unityMCP": {"url": "http://project/unity"}})  # project beats user
        self.assertEqual(folder.parent, self.folder / "logs" / "junie-mcp")

    def test_unknown_mcp_name_is_a_clear_error_in_preflight(self):
        with self.assertRaises(ValueError) as caught:
            junie_cli.mcp_flags(str(self.work), self.env(AGENT_JUNIE_LEAN_MCP="unityMCP,ghost"))
        self.assertIn("ghost", str(caught.exception))
        self.assertIn("capability_hub, unityMCP", str(caught.exception))
        provider = get_provider("junie")
        module = sys.modules[type(provider).__module__]
        with mock.patch.dict(os.environ, self.env(AGENT_JUNIE_LEAN_MCP="ghost"), clear=True), \
                mock.patch.object(module, "junie_argv", return_value=["junie"]):
            with self.assertRaises(ValueError):
                provider.command("junie-lite", "", str(self.work))


if __name__ == "__main__":
    unittest.main()
