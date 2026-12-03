"""Devin, Junie and GLM engines, the shared ACP client, and CLI install/update; no network or real CLIs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from neoxider_agents.output import OutputFilter
from neoxider_agents.providers import ACP_ENGINES, ENGINES, get_provider, hidden_options, provider_info
from neoxider_agents import installer

FAKE_ACP = '''import json,sys
from pathlib import Path
target=Path(__file__).parent
(target/"argv.json").write_text(json.dumps(sys.argv[1:]),encoding="utf-8")
for line in sys.stdin:
 message=json.loads(line)
 method=message.get("method")
 if not method:
  continue
 identity=message["id"]
 params=message.get("params") or {}
 result={}
 if method=="initialize": result={"protocolVersion":1,"agentCapabilities":{"loadSession":True}}
 elif method=="session/new": result={"sessionId":"ses_engine"}
 elif method=="session/prompt":
  (target/"prompt.txt").write_text(params["prompt"][0]["text"],encoding="utf-8")
  print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"tool_call","title":"edit file","status":"completed"}}}),flush=True)
  print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","messageId":"m1","content":{"type":"text","text":"Готово"}}}},ensure_ascii=False),flush=True)
  result={"stopReason":"end_turn"}
 print(json.dumps({"jsonrpc":"2.0","id":identity,"result":result}),flush=True)
'''


class Folder(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)


class Registry(unittest.TestCase):
    def test_new_engines_are_known_everywhere(self):
        for engine in ("devin", "junie", "glm"):
            self.assertIn(engine, ENGINES)
            self.assertIn(engine, provider_info())
            self.assertIn(engine, installer.RECIPES)
        self.assertEqual(set(ACP_ENGINES), {"kimi", "devin", "junie"})


class DevinCommands(unittest.TestCase):
    def provider(self):
        return get_provider("devin")

    def test_runs_through_the_shared_acp_client_with_model_session_and_chat_only(self):
        with patch.dict(os.environ, {"AGENT_DEVIN_BIN": sys.executable}):
            args, env = self.provider().command("swe-2-1-high", "", "D:/work", session="ses_1", chat_only=True)
        self.assertEqual(args[:5], [sys.executable, "-u", "-m", "neoxider_agents.acp", "--engine"])
        self.assertEqual(args[5], "devin")
        self.assertIn("--chat-only", args)
        self.assertEqual(args[args.index("--session") + 1], "ses_1")
        self.assertEqual(args[args.index("--model") + 1], "swe-2-1-high")
        self.assertEqual(env["PYTHONPATH"], str(ROOT))

    def test_acp_server_argv_and_effort_in_the_model_id(self):
        with patch.dict(os.environ, {"AGENT_DEVIN_BIN": sys.executable}):
            server, _ = self.provider().acp_server("glm-5-3-high")
        self.assertEqual(server[-3:], ["acp", "--model", "glm-5-3-high"])
        self.assertEqual(self.provider().resolve("glm-5-3", "high"), ("glm-5-3-high", ""))
        self.assertEqual(self.provider().resolve("glm-5-3-high", "high"), ("glm-5-3-high", ""))

    def test_default_is_swe_2_flash_at_maximum_thinking(self):
        resolve = self.provider().resolve
        self.assertEqual(resolve("default"), ("swe-2-flash-max", ""))
        self.assertEqual(resolve(""), ("swe-2-flash-max", ""))
        self.assertEqual(resolve("flash"), ("swe-2-flash-max", ""))
        self.assertEqual(resolve("swe-2-1"), ("swe-2-1-max", ""))
        self.assertEqual(resolve("swe-2-flash-high"), ("swe-2-flash-high", ""))  # an explicit effort stays
        self.assertEqual(resolve("swe-2-flash-high", "max"), ("swe-2-flash-max", ""))  # -f replaces it
        self.assertEqual(resolve("swe-2-flash-xhigh", "medium"), ("swe-2-flash-medium", ""))
        self.assertEqual(resolve("swe-2-high-lightning"), ("swe-2-high-lightning", ""))
        self.assertEqual(resolve("swe-2-lightning"), ("swe-2-max-lightning", ""))
        self.assertEqual(resolve("adaptive"), ("adaptive", ""))  # no effort ids outside the SWE families

    def test_missing_cli_fails_before_a_task_exists(self):
        with patch.dict(os.environ, {"AGENT_DEVIN_BIN": "", "PATH": ""}):
            with self.assertRaises(FileNotFoundError):
                self.provider().command("", "", "D:/work")


class JunieResolution(Folder):
    def managed(self, version="4231.3"):
        data = self.folder / "junie-data"
        exe = data / "versions" / version / "junie" / ("junie.exe" if os.name == "nt" else "junie")
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        (data / "current").write_text(version + "\n", encoding="utf-8")
        return data, exe

    def test_managed_shim_resolves_to_the_current_versions_executable(self):
        data, exe = self.managed()
        get_provider("junie")
        module = sys.modules["neoxider_provider_junie"]
        with patch.dict(os.environ, {"JUNIE_DATA": str(data)}):
            self.assertEqual(module.managed_executable(), str(exe))

    def test_a_version_cannot_escape_the_versions_folder(self):
        data, _ = self.managed()
        (data / "current").write_text("..\\..\\evil", encoding="utf-8")
        get_provider("junie")
        module = sys.modules["neoxider_provider_junie"]
        with patch.dict(os.environ, {"JUNIE_DATA": str(data)}):
            self.assertIsNone(module.managed_executable())

    @unittest.skipUnless(os.name == "nt", "the junie.bat shim exists only on Windows")
    def test_a_bat_shim_on_path_is_replaced_by_the_managed_exe(self):
        data, exe = self.managed()
        bin_dir = self.folder / "bin"
        bin_dir.mkdir()
        (bin_dir / "junie.bat").write_text("@echo off\r\n", encoding="utf-8")
        provider = get_provider("junie")
        with patch.dict(os.environ, {"JUNIE_DATA": str(data), "PATH": str(bin_dir), "AGENT_JUNIE_BIN": ""}):
            server, env = provider.acp_server("mix.normal", cwd="D:/work")
        self.assertEqual(server, [str(exe), "--acp=true", "--skip-update-check", "--model", "mix.normal"])
        self.assertEqual(env["EJ_RUNNER_PWD"], "D:/work")

    def test_command_runs_through_the_non_interactive_cli(self):
        data, _ = self.managed()
        with patch.dict(os.environ, {"JUNIE_DATA": str(data), "AGENT_JUNIE_BIN": sys.executable}):
            provider = get_provider("junie")
            model, effort = provider.resolve("junie-lite", "high")
            args, _ = provider.command(model, effort, "D:/work", session="session-1")
        self.assertIn("neoxider_agents.junie_cli", args)
        self.assertNotIn("neoxider_agents.acp", args)
        self.assertEqual(args[args.index("--model") + 1], "junie-lite")
        self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertEqual(args[args.index("--session") + 1], "session-1")


class JunieCliStream(unittest.TestCase):
    """neoxider_agents.junie_cli: Junie json-stream lines -> the ACP-shaped events the output filter reads."""

    def capture(self, lines, started_ms=1000, resumed=False):
        from neoxider_agents import junie_cli
        events = []
        with patch.object(junie_cli, "emit", events.append):
            stream = junie_cli.Stream(started_ms, resumed=resumed)
            for line in lines:
                stream.feed(line)
        return stream, events

    def test_session_steps_and_result_become_resume_hint_activity_and_final(self):
        stream, events = self.capture([
            '{"type":"session","timestamp":2000,"sessionId":"session-abc"}',
            '{"type":"step","timestamp":2100,"name":"Opened file","details":"note.txt"}',
            '{"type":"step","timestamp":2200,"name":"TASK RESULT","details":"DONE"}',
            '{"type":"result","timestamp":2300,"result":"DONE","llmUsage":[{"model":"junie-lite/gpt-6-luna",'
            '"cost":0.0,"inputTokens":10,"outputTokens":5,"cacheInputTokens":100,"cacheCreateTokens":7}]}',
        ])
        self.assertEqual(events[0], {"role": "meta", "type": "session.resume_hint", "session_id": "session-abc"})
        self.assertEqual(events[1]["part"]["tool"], "Opened file")
        self.assertEqual([e.get("type") for e in events[2:]], ["acp.final", "result"])
        self.assertEqual(events[2]["content"], "DONE")
        self.assertEqual(events[3]["usage"], {"input_tokens": 10, "output_tokens": 5,
                                              "cache_read_tokens": 100, "cache_write_tokens": 7})
        self.assertEqual(events[3]["cost"], 0.0)
        self.assertEqual(stream.final, "DONE")

    def test_a_follow_up_skips_the_replayed_steps_of_the_earlier_turn(self):
        _, events = self.capture([
            '{"type":"session","timestamp":500,"sessionId":"session-abc"}',
            '{"type":"step","timestamp":600,"name":"Edited files","details":"old turn"}',
            '{"type":"step","timestamp":1500,"name":"Opened file","details":"new turn"}',
        ], started_ms=1000, resumed=True)
        tools = [e["part"]["tool"] for e in events if e.get("type") == "tool_use"]
        self.assertEqual(tools, ["Opened file"])

    def test_failure_message_prefers_junies_own_line_and_lists_models(self):
        from neoxider_agents.junie_cli import failure_message
        self.assertEqual(failure_message(1, ["x", "Junie failed with the message: quota"]),
                         "Junie failed with the message: quota")
        message = failure_message(1, ["Invalid model: nope Available models:", "- junie-lite", "- gpt-6-luna"])
        self.assertIn("junie-lite, gpt-6-luna", message)
        self.assertIn("code 3", failure_message(3, []))

    def test_run_reports_a_nonzero_exit_and_a_missing_result_as_errors(self):
        from neoxider_agents import junie_cli
        script = "import sys; sys.stdin.read(); sys.stderr.write('Junie failed with the message: no quota\\n'); sys.exit(1)"
        events = []
        with patch.object(junie_cli, "emit", events.append):
            code = junie_cli.run([sys.executable, "-c", script], os.getcwd(), "hello")
        self.assertEqual(code, 1)
        self.assertEqual(events[-1], {"type": "error", "message": "Junie failed with the message: no quota"})
        script = "import sys; print(sys.stdin.read().strip() and '{\"type\":\"session\",\"sessionId\":\"s\"}')"
        events = []
        with patch.object(junie_cli, "emit", events.append):
            code = junie_cli.run([sys.executable, "-c", script], os.getcwd(), "hello")
        self.assertEqual(code, 1)
        self.assertEqual(events[-1]["message"], "junie finished without a result event")

    def test_run_pipes_the_prompt_and_succeeds_on_a_result(self):
        from neoxider_agents import junie_cli
        script = ("import sys, json; p = sys.stdin.buffer.read().decode('utf-8');"
                  " print(json.dumps({'type': 'result', 'result': p.strip().upper()}))")
        events = []
        with patch.object(junie_cli, "emit", events.append):
            code = junie_cli.run([sys.executable, "-c", script], os.getcwd(), "привет")
        self.assertEqual(code, 0)
        self.assertEqual(events[-1]["content"], "ПРИВЕТ")

    def test_default_model_is_junie_lite_and_max_effort_comes_from_list_models(self):
        from neoxider_agents import junie_cli
        self.assertEqual(get_provider("junie").resolve("", ""), ("junie-lite", ""))
        self.assertEqual(get_provider("junie").resolve("default", "low"), ("junie-lite", "low"))
        listing = json.dumps({"models": [{"id": "junie-lite", "efforts": ["high"]},
                                         {"id": "gpt-6-luna", "efforts": ["none", "low", "max", "medium"]}]})
        script = "import sys; print(%r)" % listing
        base = [sys.executable, "-c", script]
        self.assertEqual(junie_cli.max_effort(base, "junie-lite"), "high")
        self.assertEqual(junie_cli.max_effort(base, "gpt-6-luna"), "max")
        self.assertEqual(junie_cli.max_effort(base, "unknown"), "")
        self.assertEqual(junie_cli.max_effort([sys.executable, "-c", "print('not json')"], "junie-lite"), "")

    def test_argv_and_env(self):
        from neoxider_agents.junie_cli import build_argv, junie_env
        args = build_argv(["junie.exe"], "D:/w", "junie-lite", "high", "session-1")
        self.assertEqual(args[:6], ["junie.exe", "--input-format", "text", "--output-format", "json-stream", "--skip-update-check"])
        self.assertEqual(args[args.index("--session-id") + 1], "session-1")
        self.assertNotIn("--task", args)
        self.assertIn("stdout.encoding=UTF-8", junie_env({"JAVA_TOOL_OPTIONS": "-Xmx1g"})["JAVA_TOOL_OPTIONS"])
        self.assertTrue(junie_env({"JAVA_TOOL_OPTIONS": "-Xmx1g"})["JAVA_TOOL_OPTIONS"].startswith("-Xmx1g"))


class GlmCommands(Folder):
    def test_no_key_no_launch(self):
        with patch.dict(os.environ, {"ZAI_API_KEY": "", "GLM_API_KEY": ""}):
            with self.assertRaises(ValueError) as caught:
                get_provider("glm").command("glm-5.3", "", "D:/work")
        self.assertIn("ZAI_API_KEY", str(caught.exception))

    def test_claude_code_is_pointed_at_zai_only_through_this_process_environment(self):
        config = self.folder / "glm-config"
        with patch.dict(os.environ, {"ZAI_API_KEY": "test-key", "AGENT_GLM_CLAUDE_CONFIG_DIR": str(config), "AGENT_CLAUDE_BIN": sys.executable}):
            provider = get_provider("glm")
            model, effort = provider.resolve("")
            args, env = provider.command(model, effort, "D:/work")
        self.assertEqual(model, "glm-5.3")
        self.assertEqual(args[args.index("--model") + 1], "glm-5.3")
        self.assertIn("stream-json", args)
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://api.z.ai/api/anthropic")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "test-key")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "glm-5.3-flash")
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(config), "never the owner's own ~/.claude")
        self.assertTrue(config.is_dir())

    def test_glm_output_is_read_as_claude_stream_json(self):
        parser = OutputFilter("glm")
        parser.feed(json.dumps({"type": "system", "subtype": "init", "session_id": "ses_glm"}) + "\n")
        parser.feed(json.dumps({"type": "result", "result": "GLM answer"}) + "\n")
        self.assertEqual(parser.session, "ses_glm")
        self.assertEqual(parser.last_assistant, "GLM answer")


class SharedAcpClient(Folder):
    def invoke(self, engine, chat_only=False):
        server = self.folder / ("fake-%s.py" % engine)
        server.write_text(FAKE_ACP, encoding="utf-8")
        args = [sys.executable, "-m", "neoxider_agents.acp", "--engine", engine, "--cwd", str(self.folder), "--model", "fixture-model"]
        if chat_only:
            args.append("--chat-only")
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
        env["AGENT_%s_BIN" % engine.upper()] = str(server)
        result = subprocess.run(args, input="Длинная задача\nвторая строка".encode("utf-8"), stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, cwd=str(ROOT), timeout=30, **hidden_options())
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace") + result.stdout.decode("utf-8", "replace"))
        parser = OutputFilter(engine)
        for line in result.stdout.decode("utf-8").splitlines(True):
            parser.feed(line)
        return parser, json.loads((self.folder / "argv.json").read_text(encoding="utf-8"))

    def test_devin_prompt_answer_session_and_server_flags(self):
        parser, argv = self.invoke("devin")
        self.assertEqual((self.folder / "prompt.txt").read_text(encoding="utf-8"), "Длинная задача\nвторая строка")
        self.assertEqual(parser.last_assistant, "Готово")
        self.assertEqual(parser.session, "ses_engine")
        self.assertEqual(argv, ["acp", "--model", "fixture-model"])

    def test_junie_server_flags(self):
        parser, argv = self.invoke("junie")
        self.assertEqual(parser.last_assistant, "Готово")
        self.assertEqual(argv, ["--acp=true", "--skip-update-check", "--model", "fixture-model"])

    def test_an_engine_without_an_acp_server_reports_an_error(self):
        result = subprocess.run([sys.executable, "-m", "neoxider_agents.acp", "--engine", "gemini", "--cwd", str(self.folder)],
                                input=b"x", stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT), timeout=30,
                                env=dict(os.environ, PYTHONPATH=str(ROOT)), **hidden_options())
        self.assertEqual(result.returncode, 1)
        self.assertIn("gemini", json.loads(result.stdout.decode("utf-8").splitlines()[-1])["message"])


class Installer(unittest.TestCase):
    def test_install_routes_follow_each_vendor(self):
        with patch.object(installer, "npm_command", return_value="npm"), patch.object(installer, "platform_key", return_value="nt"):
            self.assertEqual(installer.install_plan("gemini")[0][1], ["npm", "install", "-g", "@google/gemini-cli@latest"])
            self.assertEqual(installer.install_plan("opencode")[0][1][-1], "@opencode/cli@latest")
            devin = installer.install_plan("devin")[0][1]
            self.assertEqual(devin[:5], installer.POWERSHELL)
            self.assertIn("static.devin.ai/cli/setup.ps1", devin[-1])
            self.assertIn("junie.jetbrains.com/install.ps1", installer.install_plan("junie")[0][1][-1])
            self.assertEqual(installer.install_plan("junie", "npm")[0][1][-1], "@jetbrains/junie@latest")
            self.assertIn("claude.ai/install.ps1", installer.install_plan("glm")[0][1][-1], "glm installs Claude Code")
            with self.assertRaises(ValueError):
                installer.install_plan("devin", "npm")
            with self.assertRaises(ValueError):
                installer.install_plan("nope")
        with patch.object(installer, "npm_command", return_value="npm"), patch.object(installer, "platform_key", return_value="posix"):
            self.assertEqual(installer.install_plan("devin")[0][1][:2], ["sh", "-c"])

    def test_update_follows_how_the_cli_was_installed(self):
        with patch.object(installer, "npm_command", return_value="npm"), patch.object(installer, "platform_key", return_value="nt"):
            with patch.object(installer, "installed_path", return_value="C:/npm/gemini.cmd"), \
                    patch.object(installer, "npm_global_root", return_value="C:/npm"):
                self.assertEqual(installer.update_plan("gemini")[0][1], ["npm", "install", "-g", "@google/gemini-cli@latest"])
            with patch.object(installer, "installed_path", return_value="C:/devin/devin.exe"), \
                    patch.object(installer, "npm_global_root", return_value="C:/npm"), \
                    patch.object(installer, "lists_subcommand", return_value=True):
                self.assertEqual(installer.update_plan("devin")[0][1], ["C:/devin/devin.exe", "update"])
            with patch.object(installer, "installed_path", return_value="C:/kimi/kimi.exe"), \
                    patch.object(installer, "npm_global_root", return_value="C:/npm"), \
                    patch.object(installer, "lists_subcommand", return_value=False):
                self.assertIn("code.kimi.com", installer.update_plan("kimi")[0][1][-1], "no self-update: the vendor installer again")
            with patch.object(installer, "installed_path", return_value=""):
                self.assertIn("claude.ai/install.ps1", installer.update_plan("claude")[0][1][-1], "not installed: install")

    def test_dry_run_runs_nothing_and_a_failed_step_stops_the_plan(self):
        ran = []
        with patch.object(installer, "installed_path", return_value=""), \
                patch.object(installer, "install_plan", return_value=[("fixture", ["fixture", "install"])]):
            self.assertEqual(installer.command("install", {"--dry-run": True}, ["devin"], runner=ran.append), 0)
        self.assertEqual(ran, [])
        calls = []
        self.assertEqual(installer.run_plan([("a", ["a"]), ("b", ["b"])], runner=lambda argv: calls.append(argv) or 3), 3)
        self.assertEqual(calls, [["a"]])

    def test_install_skips_an_installed_cli_and_glm_is_claude(self):
        with patch.object(installer, "installed_path", return_value="C:/claude.exe"), \
                patch.object(installer, "version_of", return_value="2.1.0"):
            ran = []
            self.assertEqual(installer.command("install", {}, ["glm", "claude"], runner=ran.append), 0)
            self.assertEqual(ran, [], "Claude Code is installed once, for glm and claude alike")
        with self.assertRaises(ValueError):
            installer.command("update", {"--all": True}, ["devin"])
        with self.assertRaises(ValueError):
            installer.command("install", {}, [])


if __name__ == "__main__":
    unittest.main()
