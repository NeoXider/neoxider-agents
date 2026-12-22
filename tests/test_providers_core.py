"""Provider contract/UTF-8/filter regressions; no provider network access."""
import importlib.util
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
from neoxider_agents.output import LIMIT, MARK, OutputFilter
from neoxider_agents.providers import CONFLICT, executable, failure_reason, get_provider, hidden_options, is_transient_failure, provider_info, which_native


class ModelRefusals(unittest.TestCase):
    def test_literal_model_suffix_and_oldest_active_refusal(self):
        from neoxider_agents import providers
        with tempfile.TemporaryDirectory() as root:
            providers.record_limit(root, "opencode", "vendor/a-max-high", "retry after 1 day",
                                   resolved_model="vendor/a-max")
            providers.record_limit(root, "opencode", "vendor/a-medium", "retry after 3s",
                                   resolved_model="vendor/a")
            saved = json.loads(providers.limits_path(root).read_text(encoding="utf-8"))["opencode"]
            now = saved["recorded_epoch"] + 3
            self.assertNotIn("opencode", providers.known_limits(root, now, model="vendor/a"))
            self.assertEqual(providers.known_limits(root, now)["opencode"]["resolved_model"], "vendor/a-max")
            providers.clear_limit(root, "opencode", model="vendor/a-max")
            self.assertNotIn("opencode", providers.known_limits(root, now))

    def test_saved_relative_units_expire_at_recorded_time(self):
        from neoxider_agents import providers
        with tempfile.TemporaryDirectory() as root:
            for hint, seconds in (("60s", 60), ("9 seconds", 9), ("1.5 minutes", 90), ("2 hrs", 7200),
                                  ("3 hours", 10800), ("1 day", 86400), ("500 ms", .5),
                                  ("5 milliseconds", .005), ("1 SEC", 1)):
                with self.subTest(hint=hint):
                    providers.record_limit(root, "opencode", "a", "rate limit, retry after " + hint)
                    row = json.loads(providers.limits_path(root).read_text(encoding="utf-8"))["opencode"]
                    end = row["recorded_epoch"] + seconds
                    self.assertIn("opencode", providers.known_limits(root, now=end - .001))
                    self.assertNotIn("opencode", providers.known_limits(root, now=end))

    def test_legacy_and_global_opencode_refusals_remain_independent(self):
        from neoxider_agents import providers
        with tempfile.TemporaryDirectory() as root:
            path = providers.limits_path(root)
            path.write_text(json.dumps({"opencode": {"model": "vendor/a-max", "resets_epoch": 4102444800}}))
            providers.record_limit(root, "opencode", "", "retry after 1 hour")
            providers.clear_limit(root, "opencode", model="vendor/b")
            self.assertIn("opencode", providers.known_limits(root, model="vendor/b"))
            providers.clear_limit(root, "opencode", model="")
            self.assertNotIn("opencode", providers.known_limits(root, model="vendor/b"))
            self.assertIn("opencode", providers.known_limits(root, model="vendor/a#medium"))


class Aliases(unittest.TestCase):
    def test_version_failure_does_not_claim_cli_is_healthy_or_missing(self):
        from neoxider_agents.providers import BaseProvider
        provider = BaseProvider()
        provider.engine = "fixture"
        with patch("neoxider_agents.providers.executable", return_value=["fixture.exe"]), \
                patch("neoxider_agents.providers.capture", return_value=(124, "")):
            info = provider.doctor()
        self.assertIsNone(info["available"])
        self.assertEqual(info["state"], "timeout")

    def test_diagnostic_capture_caps_cli_output_before_provider_json(self):
        from neoxider_agents.providers import capture
        with patch.dict(os.environ, {"AGENT_DIAGNOSTIC_HELPER": "1"}):
            with self.assertRaises(RuntimeError):
                capture([sys.executable, "-c", "print('x' * (150 * 1024))"], timeout=2)

    def test_claude_auth_malformed_result_is_unknown_not_logged_out(self):
        provider = get_provider("claude")
        module = sys.modules[type(provider).__module__]
        from neoxider_agents.providers import BaseProvider
        with patch.object(BaseProvider, "doctor", return_value=dict(engine="claude", available=True, version="fixture")), \
                patch.object(module, "executable", return_value=["fixture.exe"]), \
                patch.object(module, "capture", return_value=(1, "invalid")), \
                patch.object(provider, "_usage", return_value=(None, None, "")):
            info = provider.doctor()
        self.assertEqual(info["state"], "error")
        self.assertEqual(info["login"], "")
        self.assertIsNone(info["limits"])

    def test_codex_preserves_the_unknown_version_failure_reason(self):
        provider = get_provider('codex')
        from neoxider_agents.providers import BaseProvider
        snapshot = {"source": "latest_session", "primary": {"used_percent": 42}}
        with patch.object(provider, "_limits", return_value=snapshot), \
                patch.object(BaseProvider, 'doctor', return_value=dict(engine='codex', available=None,
                             version='?', state='error', note='CLI version probe did not succeed')):
            info = provider.doctor()
        self.assertEqual(info['state'], 'error')
        self.assertEqual(info['note'], 'CLI version probe did not succeed')
        self.assertEqual(info["limits"], snapshot)

    def test_codex_incomplete_inventory_does_not_advertise_stale_session_limits(self):
        provider = get_provider("codex")
        with patch("glob.iglob", return_value=iter(["fixture"] * 2100)), \
                patch("os.path.getmtime", return_value=1):
            self.assertIsNone(provider._limits())

    def test_codex_empty_snapshot_preserves_last_reported_windows(self):
        provider = get_provider("codex")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sessions" / "fixture.jsonl"
            path.parent.mkdir()
            path.write_text('\n'.join(json.dumps({"payload": {"rate_limits": limits}}) for limits in (
                {"primary": {"used_percent": 42}, "secondary": None},
                {"primary": None, "secondary": None})), encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": folder}):
                self.assertEqual(provider._limits()["primary"]["used_percent"], 42)

    def test_claude_reads_reported_task_windows_without_oauth(self):
        provider = get_provider("claude")
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": folder, "AGENT_CLI_LOGS": folder}):
            root = Path(folder)
            (root / "claude-task.meta").write_text("engine=claude\n", encoding="utf-8")
            (root / "claude-task.log").write_text(json.dumps({
                "type": "rate_limit_event", "rate_limit_info": {
                    "rateLimitType": "five_hour", "utilization": 0.37}
            }), encoding="utf-8")
            limits, usage, _ = provider._usage("fixture", {})
        self.assertEqual(limits["source"], "task_logs")
        self.assertEqual(limits["windows"][0]["used_percent"], 37)
        self.assertIsNone(usage)

    def test_claude_uses_the_matching_cli_usage_cache_and_preserves_zero(self):
        provider = get_provider("claude")
        with tempfile.TemporaryDirectory() as folder, \
                patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": folder, "AGENT_CLI_LOGS": folder}):
            cache = {
                "oauthAccount": {"accountUuid": "fixture-account"},
                "cachedUsageUtilization": {"accountUuid": "fixture-account", "fetchedAtMs": 1,
                                           "utilization": {"five_hour": None, "seven_day": {"utilization": 0}}}
            }
            config = Path(folder) / ".claude.json"
            config.write_text(json.dumps(cache), encoding="utf-8")
            limits, _, _ = provider._usage("fixture", {})
            self.assertEqual(limits["source"], "claude_cache")
            self.assertEqual([(w["label"], w["used_percent"]) for w in limits["windows"]], [("7d", 0)])
            cache["oauthAccount"]["accountUuid"] = "another-account"
            config.write_text(json.dumps(cache), encoding="utf-8")
            self.assertIsNone(provider._usage("fixture", {})[0])

    def test_claude_transcript_inventory_is_bounded_and_marked_partial(self):
        provider = get_provider("claude")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "transcript.jsonl"
            path.write_text('', encoding='utf-8')
            with patch("glob.iglob", return_value=iter([str(path)] * 1100)), \
                    patch.object(Path, "home", return_value=Path(folder)):
                limits, usage, note = provider._usage("fixture", {})
        self.assertTrue(usage["partial"])
        self.assertIn("Partial scan", note)
        self.assertIsNone(limits)

    def test_claude_oversized_transcript_does_not_exceed_the_byte_budget(self):
        import io
        provider = get_provider("claude")
        consumed = [0]
        class Input(io.BytesIO):
            def readline(self, size=-1):
                data = super().readline(size)
                consumed[0] += len(data)
                return data
        with tempfile.TemporaryDirectory() as folder:
            with patch("glob.iglob", return_value=iter([str(Path(folder) / "one.jsonl")])), \
                    patch("os.path.getmtime", return_value=__import__('time').time()), \
                    patch("builtins.open", return_value=Input(b'x' * (20 * 1024 * 1024))), \
                    patch.object(Path, "home", return_value=Path(folder)):
                limits, usage, note = provider._usage("fixture", {})
        self.assertTrue(usage['partial'])
        self.assertLessEqual(consumed[0], 16 * 1024 * 1024)
        self.assertIsNone(limits)

    def test_codex_default(self):
        self.assertEqual(get_provider("codex").resolve(), ("gpt-5.6-terra", "medium"))

    def test_codex_aliases(self):
        provider = get_provider("codex")
        for alias, value in (("sol", "gpt-5.6-sol"), ("terra", "gpt-5.6-terra"), ("6-sol", "gpt-6-sol"),
                             ("sol6", "gpt-6-sol"), ("luna6", "gpt-6-luna"), ("6.1-sol", "gpt-6.1-sol"), ("sol61", "gpt-6.1-sol"), ("gpt61-sol", "gpt-6.1-sol"), ("6.2-sol", "gpt-6.2-sol"), ("sol62", "gpt-6.2-sol"), ("spark", "gpt-5.3-codex-spark")):
            with self.subTest(alias=alias):
                self.assertEqual(provider.resolve(alias)[0], value)

    def test_codex_effort(self):
        self.assertEqual(get_provider("codex").resolve("high"), ("gpt-5.6-sol", "high"))
        self.assertEqual(get_provider("codex").resolve("high", "low"), ("gpt-5.6-sol", "low"))

    def test_codex_raw(self):
        self.assertEqual(get_provider("codex").resolve("gpt-6.1-sol")[0], "gpt-6.1-sol")

    def test_claude_default(self):
        self.assertEqual(get_provider("claude").resolve(), ("claude-opus-5", ""))

    def test_claude_current_aliases(self):
        provider = get_provider("claude")
        for alias, value in (("opus5", "claude-opus-5"), ("sonnet", "claude-sonnet-5"), ("opus55", "claude-opus-5-5"),
                             ("sonnet55", "claude-sonnet-5-5"), ("opus", "opus"), ("haiku", "haiku")):
            self.assertEqual(provider.resolve(alias)[0], value)

    def test_claude_effort_suffix(self):
        self.assertEqual(get_provider("claude").resolve("sonnet-low"), ("claude-sonnet-5", "low"))
        self.assertEqual(get_provider("claude").resolve("sonnet-low", "max"), ("claude-sonnet-5", "max"))
        self.assertEqual(get_provider("claude").resolve("sonnet"), ("claude-sonnet-5", "high"))

    def test_kimi_aliases(self):
        provider = get_provider("kimi")
        for alias, value in (("k3", "kimi-code/k3"), ("k3-256k", "kimi-code/k3-256k"), ("coding", "kimi-code/kimi-for-coding"),
                             ("highspeed", "kimi-code/kimi-for-coding-highspeed"), ("custom", "custom")):
            self.assertEqual(provider.resolve(alias, "high"), (value, ""))

    def test_opencode_aliases(self):
        provider = get_provider("opencode")
        # Muse Spark left the Zen free tier: "muse" is no alias any more and passes through as written.
        for alias, value in (("free", "opencode/deepseek-v4.1-flash-free"), ("deepseek", "opencode/deepseek-v4.1-flash-free"),
                             ("pickle", "opencode/big-pickle"), ("mimo", "opencode/mimo-v2.6-flash-free"),
                             ("new/free-model", "new/free-model"), ("muse", "muse")):
            self.assertEqual(provider.resolve(alias, "high"), (value, "high"))

    def test_gemini_raw(self):
        self.assertEqual(get_provider("gemini").resolve("model-id", "high"), ("model-id", ""))

    def test_provider_info_shape(self):
        self.assertEqual(set(provider_info()), {"codex", "claude", "kimi", "opencode", "gemini", "devin", "junie", "glm"})

    def test_invalid_plugin_name(self):
        with self.assertRaises(ValueError):
            get_provider("../codex")

    def test_custom_plugin(self):
        base = Path(tempfile.gettempdir()) / "agents-core/providers"
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=base) as temp:
            folder = Path(temp) / "fixture"
            folder.mkdir()
            (folder / "provider.py").write_text("from neoxider_agents.providers import BaseProvider\nclass Provider(BaseProvider):\n def resolve(self,model='',effort=''): return 'fixture',effort\n", encoding="utf-8")
            with patch.dict(os.environ, {"AGENT_PROVIDER_DIR": temp}):
                self.assertEqual(get_provider("fixture").resolve(), ("fixture", ""))


class Commands(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {"CODEX_HOME": "D:/Temp/agents-ux/providers/codex-home"}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def command(self, engine, session="", chat_only=False):
        with patch("neoxider_agents.providers.executable", return_value=[engine]), \
                patch("neoxider_agents.providers.run_supports_flag", return_value=True):
            # Plugin binds executable at import, so load inside the patch.
            return get_provider(engine).command("model", "high", "D:/Temp/agents-ux/providers", session, chat_only)

    def test_codex_prompt_from_stdin(self):
        args, _ = self.command("codex")
        self.assertEqual(args[-1], "-")
        self.assertIn("--ignore-user-config", args)
        self.assertIn("danger-full-access", args)

    def test_codex_resume_model_effort(self):
        args, _ = self.command("codex", "ses_old")
        self.assertEqual(args[-2:], ["ses_old", "-"])
        self.assertIn("resume", args)
        self.assertIn("-m", args)
        self.assertEqual(args[args.index("-m") + 1], "model")
        self.assertIn('model_reasoning_effort="high"', args)
        self.assertIn('sandbox_mode="danger-full-access"', args)

    def test_codex_chat_only_overrides_env(self):
        with patch.dict(os.environ, {"AGENT_CODEX_SANDBOX": "danger-full-access", "AGENT_CODEX_USER_CONFIG": "1", "AGENT_CODEX_MCP": "private=http://localhost"}):
            args, _ = self.command("codex", chat_only=True)
        self.assertIn("read-only", args)
        self.assertIn("--ignore-user-config", args)
        self.assertFalse(any("mcp_servers" in arg for arg in args))

    def test_codex_model_probe_disables_shell_plugins_and_web_search(self):
        with patch.dict(os.environ, {"AGENT_MODEL_PROBE": "1"}):
            probe, _ = self.command("codex", chat_only=True)
            normal, _ = self.command("codex")
        for flag in ("features.shell_tool=false", "features.plugins=false", 'web_search="disabled"'):
            self.assertIn(flag, probe)
            self.assertNotIn(flag, normal)

    def test_codex_mcp_literal_url(self):
        with patch.dict(os.environ, {"AGENT_CODEX_MCP": "unity=http://localhost:123/path?x=1, bad.name=http://bad"}):
            args, _ = self.command("codex")
        self.assertIn('mcp_servers.unity.url="http://localhost:123/path?x=1"', args)
        self.assertFalse(any("bad.name" in arg for arg in args))

    def test_codex_mcp_stdio_command_and_args(self):
        with patch.dict(os.environ, {"AGENT_CODEX_MCP": "local=cmd:python|-m|example,empty=cmd:|bad"}):
            args, _ = self.command("codex")
        self.assertIn('mcp_servers.local.command="python"', args)
        self.assertIn('mcp_servers.local.args=["-m", "example"]', args)
        self.assertFalse(any("mcp_servers.empty" in arg for arg in args))

    def test_claude_unattended_streaming(self):
        args, _ = self.command("claude")
        self.assertIn("--dangerously-skip-permissions", args)
        self.assertIn("stream-json", args)
        self.assertIn("-p", args)

    def test_claude_resume(self):
        args, _ = self.command("claude", "ses_old")
        self.assertIn("--resume", args)
        self.assertIn("ses_old", args)

    def test_claude_chat_only_zero_tools(self):
        with patch.dict(os.environ, {"AGENT_CLAUDE_PERMISSION": "--dangerously-skip-permissions"}):
            args, _ = self.command("claude", chat_only=True)
        self.assertNotIn("--dangerously-skip-permissions", args)
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(args[args.index("--tools") + 1], "")

    def test_claude_model_probe_omits_local_settings_and_hooks(self):
        with patch.dict(os.environ, {"AGENT_MODEL_PROBE": "1"}):
            args, _ = self.command("claude", chat_only=True)
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"disableAllHooks": True})

    def test_claude_stream_opt_out(self):
        with patch.dict(os.environ, {"AGENT_STREAM_TEXT": "0"}):
            args, _ = self.command("claude")
        self.assertNotIn("stream-json", args)

    def test_opencode_flags_and_small_model(self):
        args, env = self.command("opencode", "ses_old")
        self.assertIn("--auto", args)
        self.assertEqual(args[-2:], ["-s", "ses_old"])
        self.assertEqual(json.loads(env["OPENCODE_CONFIG_CONTENT"]), {"small_model": "model"})

    def test_opencode_effort_rides_inside_the_model_id_when_the_cli_has_no_variant_flag(self):
        with patch("neoxider_agents.providers.executable", return_value=["opencode"]), \
                patch("neoxider_agents.providers.run_supports_flag", return_value=False):
            provider = get_provider("opencode")
            args, _ = provider.command("opencode/hy4-flash-free", "high", "D:/Temp/agents-ux/providers", "", False)
            self.assertNotIn("--variant", args)
            self.assertEqual(args[args.index("-m") + 1], "opencode/hy4-flash-free#high")
            args, _ = provider.command("opencode/hy4-flash-free#max", "high", "D:/Temp/agents-ux/providers", "", False)
            self.assertEqual(args[args.index("-m") + 1], "opencode/hy4-flash-free#max")
            args, _ = provider.command("", "high", "D:/Temp/agents-ux/providers", "", False)
            self.assertNotIn("-m", args)
            self.assertNotIn("--variant", args)

    def test_opencode_keeps_the_variant_flag_on_a_cli_that_has_it(self):
        args, _ = self.command("opencode")
        self.assertEqual(args[args.index("-m"):args.index("-m") + 4], ["-m", "model", "--variant", "high"])

    def test_opencode_standalone_server_is_opt_in_and_needs_the_cli_flag(self):
        with patch("neoxider_agents.providers.executable", return_value=["opencode"]),                 patch("neoxider_agents.providers.run_supports_flag", return_value=True):
            provider = get_provider("opencode")
            args, _ = provider.command("model", "high", "D:/Temp/agents-ux/providers", "", False)
            self.assertNotIn("--standalone", args)
            with patch.dict(os.environ, {"AGENT_OPENCODE_STANDALONE": "1"}):
                args, _ = provider.command("model", "high", "D:/Temp/agents-ux/providers", "", False)
            self.assertIn("--standalone", args)
        with patch("neoxider_agents.providers.executable", return_value=["pinned-opencode"]), \
                patch("neoxider_agents.providers.run_supports_flag", return_value=False), \
                patch.dict(os.environ, {"AGENT_OPENCODE_STANDALONE": "1"}), \
                patch("neoxider_agents.providers.capture") as capture:
            for response in ((124, ""), (0, "2.5.1"), (1, "1.20.1")):
                capture.return_value = response
                with self.assertRaisesRegex(ValueError, "standalone"):
                    get_provider("opencode").command("model", "high", "work")
                capture.assert_called_with(["pinned-opencode", "--version"])
            capture.return_value = (0, "1.18.16")
            args, _ = get_provider("opencode").command("model", "high", "work")
            self.assertNotIn("--standalone", args)

    def test_opencode_directory_flag_dropped_when_cli_lacks_it(self):
        with patch("neoxider_agents.providers.executable", return_value=["opencode"]), \
                patch("neoxider_agents.providers.run_supports_flag", return_value=False):
            args, _ = get_provider("opencode").command("model", "high", "D:/Temp/agents-ux/providers", "ses_old", False)
        self.assertNotIn("--dir", args)

    def test_run_supports_flag_cached_and_failures(self):
        from neoxider_agents.providers import run_supports_flag
        run_supports_flag.cache_clear()
        self.addCleanup(run_supports_flag.cache_clear)
        with patch("neoxider_agents.providers.executable", return_value=["opencode"]), \
                patch("neoxider_agents.providers.subprocess.run") as run:
            run.return_value = type("R", (), {"returncode": 0, "stdout": b'FLAGS\n  --session, -s string\n  --dir string  Working directory'})()
            self.assertTrue(run_supports_flag("opencode", "dir"))
            self.assertTrue(run_supports_flag("opencode", "dir"))
            self.assertEqual(run.call_count, 1)
            run_supports_flag.cache_clear()
            run.return_value = type("R", (), {"returncode": 0, "stdout": b'FLAGS\n  --session, -s string'})()
            self.assertFalse(run_supports_flag("opencode", "dir"))
            run_supports_flag.cache_clear()
            run.return_value = type("R", (), {"returncode": 1, "stdout": b""})()
            self.assertFalse(run_supports_flag("opencode", "dir"))

    def test_opencode_directory_explicit(self):
        args, _ = self.command("opencode", "ses_old")
        self.assertEqual(args[args.index("--dir") + 1], "D:/Temp/agents-ux/providers")

    def test_opencode_respects_config(self):
        with patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": '{"small_model":"custom"}'}):
            _, env = self.command("opencode")
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", env)

    def test_opencode_chat_only_places_config_where_pinned_cli_looks(self):
        # The pinned CLI finds agents only in <cwd>/opencode.json: the command asks the turn runner
        # to stage that copy for the turn; building the command itself writes nothing.
        import tempfile as _tempfile
        from neoxider_agents.runtime import STAGE_KEY, stage_files, unstage_files
        with _tempfile.TemporaryDirectory() as scratch:
            with patch("neoxider_agents.providers.executable", return_value=["opencode"]), \
                    patch("neoxider_agents.providers.run_supports_flag", return_value=True):
                _args, env = get_provider("opencode").command("model", "", scratch, "", True)
            target = Path(scratch) / "opencode.json"
            self.assertFalse(target.exists(), "building a command must not write into the workdir")
            staged = stage_files(env[STAGE_KEY])
            self.assertEqual([str(target)], staged)
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("neoxider-chat-only", data["agent"])
            self.assertEqual(data["agent"]["neoxider-chat-only"]["tools"], {"*": False})
            unstage_files(staged)
            self.assertFalse(target.exists(), "the staged copy is removed when the turn ends")

    def test_opencode_stage_never_touches_an_existing_project_config(self):
        import tempfile as _tempfile
        from neoxider_agents.runtime import STAGE_KEY, stage_files, unstage_files
        with _tempfile.TemporaryDirectory() as scratch:
            target = Path(scratch) / "opencode.json"
            target.write_text('{"own": true}', encoding="utf-8")
            with patch("neoxider_agents.providers.executable", return_value=["opencode"]), \
                    patch("neoxider_agents.providers.run_supports_flag", return_value=True):
                _args, env = get_provider("opencode").command("model", "", scratch, "", True)
            staged = stage_files(env[STAGE_KEY])
            self.assertEqual([], staged)
            unstage_files(staged)
            self.assertEqual('{"own": true}', target.read_text(encoding="utf-8"))

    def test_opencode_chat_only_config(self):
        args, env = self.command("opencode", chat_only=True)
        self.assertIn("--standalone", args)
        self.assertIn("neoxider-chat-only", args)
        data = json.loads(Path(env["OPENCODE_CONFIG"]).read_text(encoding="utf-8"))
        self.assertEqual(data["agent"]["neoxider-chat-only"]["tools"], {"*": False})

    def test_opencode_bridge_stages_only_in_the_private_config_directory(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.dict(os.environ, {"AGENT_OPENCODE_BRIDGE_CONFIG": root,
                                        "AGENT_OPENCODE_STANDALONE": "1",
                                        "AGENT_OPENCODE_FREETIER_COMPAT": "1"}):
                args, env = self.command("opencode", chat_only=True)
            self.assertIn("--standalone", args)
            self.assertIn("neoxider-freetier", args)
            self.assertEqual(json.loads(env["NEOXIDER_STAGE_FILES"]),
                             {str(Path(root) / "opencode.json"): env["OPENCODE_CONFIG"]})
            self.assertFalse(list(Path(root).iterdir()))

    def test_opencode_freetier_compat_selects_reduced_profile(self):
        with patch.dict(os.environ, {"AGENT_OPENCODE_FREETIER_COMPAT": "1"}):
            args, env = self.command("opencode", chat_only=True)
        self.assertIn("neoxider-freetier", args)
        self.assertNotIn("neoxider-chat-only", args)
        self.assertTrue(env["OPENCODE_CONFIG"].endswith("chat-freetier.json"))
        data = json.loads(Path(env["OPENCODE_CONFIG"]).read_text(encoding="utf-8"))
        tools = data["agent"]["neoxider-freetier"]["tools"]
        self.assertEqual(tools["*"], False)
        for forbidden in ("bash", "edit", "write", "question", "task"):
            self.assertNotIn(forbidden, tools)
        for allowed in ("glob", "grep", "read", "skill", "todowrite", "webfetch",
                        "websearch", "goal_clear", "goal_set", "goal_status",
                        "list_mcp_resource_templates", "list_mcp_resources",
                        "read_mcp_resource"):
            self.assertEqual(tools.get(allowed), True)

    def test_opencode_freetier_compat_needs_chat_only(self):
        with patch.dict(os.environ, {"AGENT_OPENCODE_FREETIER_COMPAT": "1"}):
            args, env = self.command("opencode")
        self.assertFalse(any("neoxider-freetier" in arg for arg in args))
        self.assertFalse(any("neoxider-chat-only" in arg for arg in args))
        self.assertNotIn("OPENCODE_CONFIG", env)

    def opencode_chat_only(self, model):
        with patch("neoxider_agents.providers.executable", return_value=["opencode"]):
            return get_provider("opencode").command(model, "", "D:/Temp/agents-ux/providers", "", True)

    def test_opencode_free_tier_route_gets_reduced_profile_automatically(self):
        for model in ("opencode/deepseek-v4.1-flash-free", "opencode/big-pickle", "nemotron-3-ultra-free"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_OPENCODE_FREETIER_COMPAT", None)
                args, env = self.opencode_chat_only(model)
            self.assertIn("neoxider-freetier", args, model)
            self.assertTrue(env["OPENCODE_CONFIG"].endswith("chat-freetier.json"), model)

    def test_opencode_logged_in_route_keeps_zero_tool_profile(self):
        for model in ("anthropic/claude-sonnet-5-5", "openai/gpt-6", "openrouter/deepseek/deepseek-chat", "opencode/some-paid"):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGENT_OPENCODE_FREETIER_COMPAT", None)
                args, env = self.opencode_chat_only(model)
            self.assertIn("neoxider-chat-only", args, model)
            self.assertTrue(env["OPENCODE_CONFIG"].endswith("chat-only.json"), model)

    def test_opencode_freetier_compat_zero_forces_strict_profile(self):
        with patch.dict(os.environ, {"AGENT_OPENCODE_FREETIER_COMPAT": "0"}):
            args, _ = self.opencode_chat_only("opencode/deepseek-v4.1-flash-free")
        self.assertIn("neoxider-chat-only", args)

    def test_kimi_uses_acp_prompt_transport(self):
        args, _ = self.command("kimi")
        self.assertTrue(any("acp_adapter.py" in arg for arg in args))
        self.assertNotIn("--prompt", args)

    def test_kimi_missing_cli_preflight(self):
        with patch("neoxider_agents.providers.executable", side_effect=FileNotFoundError("fixture Kimi CLI missing")):
            provider = get_provider("kimi")
            with self.assertRaisesRegex(FileNotFoundError, "Kimi CLI missing"):
                provider.command("kimi-code/k3", "", "D:/Temp/agents-ux/providers")

    def test_gemini_safe_chat_mode(self):
        args, env = self.command("gemini", chat_only=True)
        self.assertIn("plan", args)
        self.assertNotIn("--yolo", args)
        self.assertEqual(env["GEMINI_CLI_NO_RELAUNCH"], "1")

    def test_gemini_resume_uses_the_exact_saved_uuid_and_streams_output(self):
        session = "12345678-1234-4234-8234-123456789abc"
        args, _ = self.command("gemini", session)
        self.assertEqual(args[args.index("--resume") + 1], session)
        self.assertIn("stream-json", args)
        output = OutputFilter("gemini")
        for event in ({"type": "init", "session_id": session},
                      {"type": "message", "role": "user", "content": "prompt"},
                      {"type": "message", "role": "assistant", "content": "answer", "delta": True}):
            output.feed(json.dumps(event))
        self.assertEqual(output.session, session)
        self.assertEqual("".join(output.iter_answer()), "answer\n")
        with self.assertRaises(ValueError):
            self.command("gemini", "ses_old")

    def test_codex_lock_free(self):
        self.assertEqual(get_provider("codex").prepare_resume("not-created", ""), "")

    def test_codex_lock_held_timeout(self):
        provider = get_provider("codex")
        with patch.object(provider, "writer_held", return_value=True), patch.dict(os.environ, {"AGENT_CODEX_WRITER_WAIT_SEC": "0"}):
            with self.assertRaises(ValueError) as caught:
                provider.prepare_resume("ses_locked", "")
            self.assertEqual(caught.exception.code, 75)


class NativeLaunchers(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()) / "agents-core/providers"
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    @unittest.skipUnless(os.name == "nt", "Windows npm launcher format")
    def test_native_exe_unwrapped(self):
        (self.folder / "engine.exe").touch()
        launcher = self.folder / "engine.cmd"
        launcher.write_text('"%dp0%\\engine.exe" %*', encoding="utf-8")
        with patch.dict(os.environ, {"AGENT_TEST_BIN": str(launcher)}):
            self.assertEqual(executable("test"), [str(self.folder / "engine.exe")])

    @unittest.skipUnless(os.name == "nt", "Windows npm launcher format")
    def test_node_js_unwrapped(self):
        (self.folder / "engine.js").touch()
        (self.folder / "node.exe").touch()
        launcher = self.folder / "engine.cmd"
        launcher.write_text('"%dp0%\\node.exe" "%dp0%\\engine.js" %*', encoding="utf-8")
        with patch.dict(os.environ, {"AGENT_TEST_BIN": str(launcher)}):
            self.assertEqual(executable("test"), [str(self.folder / "node.exe"), str(self.folder / "engine.js")])

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_extensionless_shell_shim_is_never_launched(self):
        shim_dir = self.folder / "shim"
        npm_dir = self.folder / "npm"
        shim_dir.mkdir()
        npm_dir.mkdir()
        (shim_dir / "tool").write_text("#!/bin/sh\n", encoding="utf-8")
        (npm_dir / "tool").write_text("#!/bin/sh\n", encoding="utf-8")
        (npm_dir / "tool.exe").touch()
        path = os.pathsep.join((str(shim_dir), str(npm_dir)))
        with patch.dict(os.environ, {"PATH": path, "PATHEXT": ".EXE;.CMD"}):
            os.environ.pop("AGENT_TOOL_BIN", None)
            self.assertEqual(Path(which_native("tool")), npm_dir / "tool.exe")
            self.assertEqual([Path(item) for item in executable("tool")], [npm_dir / "tool.exe"])

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_stable_real_copy_next_to_a_shim_wins(self):
        (self.folder / "tool").write_text("#!/bin/sh\n", encoding="utf-8")
        (self.folder / "tool-real.exe").touch()
        with patch.dict(os.environ, {"PATH": str(self.folder), "PATHEXT": ".EXE;.CMD"}):
            os.environ.pop("AGENT_TOOL_BIN", None)
            self.assertEqual(Path(which_native("tool")), self.folder / "tool-real.exe")

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_the_launcher_target_wins_over_a_stale_real_copy(self):
        # Regression 2026-11-26: opencode.cmd and the sh shim had moved to 2.0.32 while an old
        # opencode-real.exe (1.18.27) stayed next to them; the stale copy was launched and failed.
        (self.folder / "tool-real.exe").touch()
        (self.folder / "tool-real-2.exe").touch()
        (self.folder / "tool.cmd").write_text('@echo off\n"%~dp0tool-real-2.exe" %*\n', encoding="utf-8")
        with patch.dict(os.environ, {"PATH": str(self.folder), "PATHEXT": ".EXE;.CMD"}):
            os.environ.pop("AGENT_TOOL_BIN", None)
            self.assertEqual([Path(item) for item in executable("tool")], [self.folder / "tool-real-2.exe"])

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_an_extensionless_shim_resolves_to_the_file_it_execs(self):
        (self.folder / "tool-real.exe").touch()
        target = self.folder / "tool-real-2.exe"
        target.touch()
        msys = "/" + str(target)[0].lower() + str(target)[2:].replace("\\", "/")
        (self.folder / "tool").write_text('#!/bin/sh\nexec "%s" "$@"\n' % msys, encoding="utf-8")
        with patch.dict(os.environ, {"PATH": str(self.folder), "PATHEXT": ".EXE"}):
            os.environ.pop("AGENT_TOOL_BIN", None)
            self.assertEqual(Path(which_native("tool")), target)

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_a_shim_that_runs_an_interpreter_is_not_taken_for_the_cli(self):
        shim_dir, npm_dir = self.folder / "shim", self.folder / "npm"
        shim_dir.mkdir()
        npm_dir.mkdir()
        node, script = npm_dir / "node.exe", npm_dir / "cli.js"
        node.touch()
        script.touch()
        (shim_dir / "tool").write_text('#!/bin/sh\nexec "%s" "%s" "$@"\n' % (node, script), encoding="utf-8")
        (npm_dir / "tool.cmd").write_text('@"%~dp0node.exe" "%~dp0cli.js" %*\n', encoding="utf-8")
        from neoxider_agents.providers import shim_target
        self.assertIsNone(shim_target(shim_dir / "tool"), "node.exe alone is not the CLI")
        path = os.pathsep.join((str(shim_dir), str(npm_dir)))
        with patch.dict(os.environ, {"PATH": path, "PATHEXT": ".EXE;.CMD"}), \
                patch("neoxider_agents.providers.shutil.which", return_value=str(shim_dir / "tool")):
            os.environ.pop("AGENT_TOOL_BIN", None)
            self.assertEqual([Path(item) for item in executable("tool")], [node, script])

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_an_unreadable_launcher_falls_back_to_the_real_copy(self):
        (self.folder / "tool.cmd").write_text("@echo off\ntool-2.exe %*\n", encoding="utf-8")
        (self.folder / "tool-real.exe").touch()
        with patch.dict(os.environ, {"PATH": str(self.folder), "PATHEXT": ".EXE;.CMD"}):
            os.environ.pop("AGENT_TOOL_BIN", None)
            self.assertEqual([Path(item) for item in executable("tool")], [self.folder / "tool-real.exe"])

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_a_launcher_with_an_absolute_target_is_unwrapped(self):
        target = self.folder / "other" / "tool-2.exe"
        target.parent.mkdir()
        target.touch()
        (self.folder / "tool.cmd").write_text('@echo off\n"%s" %%*\n' % target, encoding="utf-8")
        with patch.dict(os.environ, {"PATH": str(self.folder), "PATHEXT": ".EXE;.CMD"}):
            os.environ.pop("AGENT_TOOL_BIN", None)
            self.assertEqual([Path(item) for item in executable("tool")], [target])

    @unittest.skipUnless(os.name == "nt", "Windows extensionless shell shims")
    def test_extensionless_only_lookup_reports_missing(self):
        (self.folder / "tool").write_text("#!/bin/sh\n", encoding="utf-8")
        with patch.dict(os.environ, {"PATH": str(self.folder), "PATHEXT": ".EXE;.CMD"}):
            self.assertIsNone(which_native("tool"))


class LogLevelSpelling(unittest.TestCase):
    """The installed CLI's `run --help` decides how --log-level is spelled (1.x: ERROR, 2.x: error)."""

    def level_for(self, help_text, code=0):
        from neoxider_agents import providers
        providers.run_supports_flag.cache_clear()
        self.addCleanup(providers.run_supports_flag.cache_clear)
        with patch.object(providers, "executable", return_value=["tool"]), \
                patch.object(providers, "capture", return_value=(code, help_text)):
            return providers.run_log_level("tool")

    def test_the_launch_uses_the_spelling_of_the_binary_it_runs(self):
        # The probe must ask the argv the launch really uses (an isolated profile pins its own binary).
        from neoxider_agents import providers
        providers.run_supports_flag.cache_clear()
        self.addCleanup(providers.run_supports_flag.cache_clear)
        seen = []

        def fake_capture(argv, timeout=8):
            seen.append(list(argv))
            return 0, '--log-level  [choices: "DEBUG", "INFO", "WARN", "ERROR"]'
        # The plugin binds `executable` when it is loaded (an isolated profile swaps it there);
        # the shared probes in neoxider_agents.providers see the PATH CLI instead.
        with patch.object(providers, "executable", return_value=["pinned-1x"]):
            provider = get_provider("opencode")
        with patch.object(providers, "capture", side_effect=fake_capture), \
                patch.object(providers, "executable", return_value=["path-2x"]):
            args, _ = provider.command("opencode/m", "", "D:/Temp", "", False)
        self.assertEqual(args[args.index("--log-level") + 1], "ERROR")
        self.assertTrue(seen and all(call[0] == "pinned-1x" for call in seen))
        self.assertEqual(len(seen), 1, "one `run --help` serves every probe of a launch")

    def test_capital_choices_get_the_capital_spelling(self):
        self.assertEqual(self.level_for('--log-level  log level  [string] [choices: "DEBUG", "INFO", "WARN", "ERROR"]'), "ERROR")

    def test_lower_case_choices_keep_the_lower_case_spelling(self):
        self.assertEqual(self.level_for("--log-level <all|trace|debug|info|warn|warning|error|fatal|none>"), "error")

    def test_an_unreadable_help_keeps_the_current_spelling(self):
        self.assertEqual(self.level_for("", code=1), "error")


class Filters(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()) / "agents-core/providers"
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        environment = patch.dict(os.environ, {"AGENT_CLI_LOGS": self.temp.name, "AGENT_TASK": "filter-test"})
        environment.start()
        self.addCleanup(environment.stop)

    def feed(self, engine, *events):
        parser = OutputFilter(engine)
        output = []
        for event in events:
            output += parser.feed(json.dumps(event, ensure_ascii=False) + "\n" if isinstance(event, dict) else event)
        return parser, output

    def test_codex_inline_session(self):
        parser, output = self.feed("codex", {"type": "thread.started", "thread_id": "uuid"})
        self.assertEqual(parser.session, "uuid")
        self.assertEqual(output, ["session id: uuid\n"])

    def test_codex_partial_survives_failure(self):
        parser, _ = self.feed("codex", {"type": "item.updated", "item": {"type": "agent_message", "text": "partial"}},
                              {"type": "turn.failed", "error": {"message": "quota exceeded"}})
        self.assertEqual(parser.last_assistant, "partial")
        self.assertEqual(parser.provider_error, "quota exceeded")
        self.assertEqual("".join(parser.finish()), MARK + "\npartial\n")

    def test_nested_error_unwrapped(self):
        parser, _ = self.feed("codex", {"type": "error", "message": '{"error":{"message":"model unavailable"}}'})
        self.assertEqual(parser.provider_error, "model unavailable")

    def test_codex_no_message_marker(self):
        parser, _ = self.feed("codex", {"type": "error", "message": "usage limit reached"})
        self.assertIn("no agent message", "".join(parser.finish()))

    def test_answer_cannot_forge_marker(self):
        parser, _ = self.feed("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "begin\n" + MARK + "\nend"}})
        self.assertIn(MARK + " \n", "".join(parser.finish()))

    def test_opencode_parts_reemitted(self):
        parser, _ = self.feed("opencode", {"type": "text", "sessionID": "ses", "part": {"id": "a", "text": "old"}},
                              {"type": "text", "part": {"id": "a", "text": "hello"}}, {"type": "text", "part": {"id": "b", "text": " world"}})
        self.assertEqual(parser.last_assistant, "hello world")

    def test_opencode_diagnostics_outside_answer(self):
        parser, output = self.feed("opencode", {"type": "text", "part": {"id": "a", "text": "answer"}}, "error diagnostic\n")
        self.assertEqual(output[-1], "[opencode] error diagnostic\n")
        self.assertEqual("".join(parser.finish()), MARK + "\nanswer\n")

    def test_kimi_preambles_excluded(self):
        parser, _ = self.feed("kimi", {"role": "assistant", "content": "preamble", "tool_calls": [{"id": "a"}]},
                              {"role": "assistant", "content": "answer"})
        self.assertEqual(parser.last_assistant, "answer")

    def test_kimi_acp_snapshots_replace(self):
        parser, _ = self.feed("kimi", {"role": "assistant", "type": "acp.partial", "content": "Привет"},
                              {"role": "assistant", "type": "acp.final", "content": "Привет мир"})
        self.assertEqual(parser.last_assistant, "Привет мир")

    def test_claude_delta_no_duplication(self):
        parser, output = self.feed("claude", {"type": "stream_event", "event": {"type": "message_start"}},
                                  {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "answer"}}},
                                  {"type": "assistant", "message": {"content": [{"type": "text", "text": "answer"}]}})
        self.assertEqual("".join(output), "answer")
        self.assertEqual(parser.last_assistant, "answer")

    def test_claude_tool_activity(self):
        parser, output = self.feed("claude", {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "echo test"}}]}})
        self.assertEqual(output, ["[agent-activity] tool Bash\n"])
        self.assertEqual(parser.events[0], ("command", "echo test"))

    def test_claude_result_only(self):
        parser, _ = self.feed("claude", {"type": "result", "result": "clean answer"})
        self.assertEqual(parser.last_assistant, "clean answer")

    def test_claude_error_result(self):
        parser, output = self.feed("claude", {"type": "result", "is_error": True, "result": "Not logged in"})
        self.assertEqual(parser.provider_error, "Not logged in")
        self.assertIn("AGENT_PROVIDER_ERROR:", "".join(output))

    def test_claude_inline_session(self):
        parser, output = self.feed("claude", {"type": "system", "subtype": "init", "session_id": "uuid"})
        self.assertEqual(output, ["session id: uuid\n"])

    def test_live_generic_limit_words_ignored(self):
        parser, _ = self.feed("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "Fix rate limit handling"}})
        self.assertEqual(parser.provider_error, "")
        self.assertEqual(parser.final_failure(0), "")

    def test_finish_idempotent(self):
        parser, _ = self.feed("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}})
        self.assertTrue(parser.finish())
        self.assertEqual(parser.finish(), [])

    def test_raw_memory_bounded(self):
        parser = OutputFilter("codex")
        for _ in range(1024):
            parser.feed("x" * 10000 + "\n")
        self.assertLessEqual(parser.raw_size, LIMIT)

    def test_partial_memory_bounded(self):
        parser, _ = self.feed("codex", {"type": "item.updated", "item": {"type": "agent_message", "text": "x" * (LIMIT * 5)}})
        self.assertLessEqual(len(parser.last_assistant), LIMIT)

    def test_large_codex_answer_replayed_exactly(self):
        text = "Привет世界" * 50000 + "\n" + MARK + "\nlast"
        parser, _ = self.feed("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        chunks = list(parser.finish())
        self.assertEqual("".join(chunks), MARK + "\n" + text.replace(MARK, MARK + " ") + "\n")
        self.assertLessEqual(max(map(len, chunks)), 65536)
        self.assertLessEqual(len(parser.last_assistant), LIMIT)
        self.assertTrue(str(parser.answer_path).startswith(self.temp.name))

    def test_large_opencode_part_replacement(self):
        parser, _ = self.feed("opencode", {"type": "text", "part": {"id": "first", "text": "old" * 150000}},
                             {"type": "text", "part": {"id": "second", "text": " middle"}},
                             {"type": "text", "part": {"id": "first", "text": "Ю" * 300000}})
        self.assertEqual("".join(parser.finish()), MARK + "\n" + "Ю" * 300000 + " middle\n")
        self.assertLessEqual(len(parser.last_assistant), LIMIT)

    def test_large_claude_delta_replay(self):
        parser = OutputFilter("claude")
        for _ in range(100):
            parser.feed(json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Ю" * 4000}}}) + "\n")
        self.assertEqual("".join(parser.finish()).lstrip("\n"), MARK + "\n" + "Ю" * 400000 + "\n")
        self.assertLessEqual(len(parser.last_assistant), LIMIT)

    def test_large_opencode_unicode_whitespace(self):
        text = "\u3000" * 150000 + "answer" + "\u3000" * 150000
        parser, _ = self.feed("opencode", {"type": "text", "part": {"id": "first", "text": text}})
        self.assertEqual("".join(parser.finish()), MARK + "\nanswer\n")

    def test_thinking_not_in_digest(self):
        parser, _ = self.feed("codex", {"type": "item.started", "item": {"type": "reasoning", "text": "private reasoning"}})
        self.assertEqual(parser.events, [("thinking", "thinking")])


class Classification(unittest.TestCase):
    def test_prompt_echo_ignored(self):
        self.assertEqual(failure_reason("rate limit in prompt\n" + MARK + "\nhealthy\n"), "")

    def test_live_only_explicit(self):
        self.assertEqual(failure_reason("rate limit\n", live=True), "")
        self.assertEqual(failure_reason("AGENT_PROVIDER_ERROR: quota exceeded\n", live=True), "quota exceeded")

    def test_postmortem_model_error(self):
        self.assertIn("newer version", failure_reason("Model requires a newer version of Codex"))

    def test_transient_auth_not_retryable(self):
        self.assertFalse(is_transient_failure("unauthorized HTTP 503"))
        self.assertTrue(is_transient_failure("ECONNRESET"))

    def test_transport_retry_reason(self):
        from neoxider_agents.providers import transport_retry_reason
        for text in ('{"type": "provider.transport", "message": "Can\'t reach opencode.ai"}',
                     "getaddrinfo ENOTFOUND opencode.ai", "ECONNRESET: The socket connection was closed unexpectedly",
                     "fetch failed", "connection reset by peer", "EAI_AGAIN",
                     "Reconnecting... waiting for network (Connection failed: error sending request)",
                     "OpenCode server unreachable: POST /api/session/ses_x/prompt: timed out",
                     '{"type": "provider.no-route", "message": "Model unavailable: openrouter/meta/muse-ember-1.1:free"}',
                     "no available provider for model (temporarily unavailable)"):
            self.assertTrue(transport_retry_reason(text), text)
        for text in ("", None, "usage limit reached", "401 unauthorized ECONNRESET", "rate limit; fetch failed",
                     "model foo/bar not found", "provider returned an empty answer",
                     "error sending request: HTTP 401", "error sending request: 429 Too Many Requests",
                     "unauthorized provider.no-route", "payment required; server unreachable"):
            self.assertEqual(transport_retry_reason(text), "", text)

    def test_opencode_retry_policy(self):
        provider = get_provider("opencode")
        self.assertTrue(provider.retry_reason("fetch failed", 1))
        for code in (0, 124, 125, 126):
            self.assertEqual(provider.retry_reason("fetch failed", code), "")
        self.assertEqual(provider.retry_reason("rate limit fetch failed", 1), "")

    def test_opencode_backoff(self):
        provider = get_provider("opencode")
        self.assertEqual([provider.retry_delay(n) for n in (1, 2, 3, 8)], [15, 30, 60, 120])

    def test_codex_conflict_retry_only_resume(self):
        provider = get_provider("codex")
        self.assertTrue(provider.retry_reason("already has an active writer", 1, "ses"))
        self.assertEqual(provider.retry_reason("already has an active writer", 1), "")


class ACPTransport(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()) / "agents-core/providers"
        base.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.server = self.folder / "fake-kimi.py"
        self.server.write_text('''import json,sys
from pathlib import Path
target=Path(__file__).parent
for line in sys.stdin:
 message=json.loads(line)
 method=message.get("method")
 if not method:
  (target/"permission.json").write_text(json.dumps(message),encoding="utf-8")
  continue
 identity=message["id"]
 params=message.get("params") or {}
 with (target/"requests.jsonl").open("a",encoding="utf-8") as capture:
  capture.write(json.dumps(message,ensure_ascii=False)+"\\n")
 result={}
 if method=="initialize": result={"protocolVersion":1,"agentCapabilities":{"loadSession":True}}
 elif method=="session/new": result={"sessionId":"ses_fake"}
 elif method=="session/load":
  print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"OLD REPLAY"}}}}),flush=True)
 elif method=="session/prompt":
  prompt=params["prompt"][0]["text"]
  (target/"prompt.txt").write_text(prompt,encoding="utf-8")
  for text in ["Привет", " мир"]:
   print(json.dumps({"jsonrpc":"2.0","method":"session/update","params":{"update":{"sessionUpdate":"agent_message_chunk","messageId":"new","content":{"type":"text","text":text}}}},ensure_ascii=False),flush=True)
  print(json.dumps({"jsonrpc":"2.0","id":99,"method":"session/request_permission","params":{"options":[{"kind":"allow_once","optionId":"yes"}]}}),flush=True)
  response=json.loads(sys.stdin.readline())
  (target/"permission.json").write_text(json.dumps(response),encoding="utf-8")
  result={"stopReason":"end_turn"}
 print(json.dumps({"jsonrpc":"2.0","id":identity,"result":result}),flush=True)
''', encoding="utf-8")

    def invoke(self, prompt="Точное сообщение\nВторая строка", session="", chat_only=False):
        args = [sys.executable, str(ROOT / "providers/kimi/acp_adapter.py"), "--cwd", str(self.folder), "--model", "kimi-code/k3"]
        if session:
            args += ["--session", session]
        if chat_only:
            args += ["--chat-only"]
        prompt_path = self.folder / "input.txt"
        prompt_path.write_bytes(prompt.encode("utf-8"))
        env = dict(os.environ, AGENT_KIMI_BIN=str(self.server), PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
        with prompt_path.open("rb") as source:
            result = subprocess.run(args, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    env=env, timeout=15, **hidden_options())
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace") + result.stdout.decode("utf-8", "replace"))
        parser = OutputFilter("kimi")
        for line in result.stdout.decode("utf-8").splitlines(True):
            parser.feed(line)
        return parser

    def test_utf8_file_prompt_round_trip(self):
        parser = self.invoke()
        self.assertEqual((self.folder / "prompt.txt").read_text(encoding="utf-8"), "Точное сообщение\nВторая строка")
        self.assertEqual(parser.last_assistant, "Привет мир")
        self.assertEqual(parser.session, "ses_fake")

    def test_long_prompt_never_argv(self):
        text = "Юникод " * 8000
        parser = self.invoke(text)
        self.assertEqual((self.folder / "prompt.txt").read_text(encoding="utf-8"), text)
        self.assertEqual(parser.last_assistant, "Привет мир")

    def test_resume_replay_excluded(self):
        parser = self.invoke(session="ses_original")
        self.assertEqual(parser.session, "ses_original")
        self.assertEqual(parser.last_assistant, "Привет мир")
        self.assertNotIn("OLD REPLAY", parser.last_assistant)

    def test_normal_permission_auto_approved(self):
        self.invoke()
        result = json.loads((self.folder / "permission.json").read_text())
        self.assertEqual(result["result"]["outcome"], {"outcome": "selected", "optionId": "yes"})

    def test_chat_permission_denied(self):
        self.invoke(chat_only=True)
        result = json.loads((self.folder / "permission.json").read_text())
        self.assertEqual(result["result"]["outcome"], {"outcome": "cancelled"})


def prove_defects():
    """Plant source defects in isolated copies and demand the targeted test fail."""
    import shutil
    base = Path(tempfile.gettempdir()) / "agents-core/providers"
    base.mkdir(parents=True, exist_ok=True)
    defects = [
        ("providers/codex/provider.py", '"": "gpt-5.6-terra"', '"": "wrong-default"', "Aliases.test_codex_default"),
        ("providers/codex/provider.py", 'sandbox = "read-only" if chat_only', 'sandbox = "danger-full-access" if chat_only', "Commands.test_codex_chat_only_overrides_env"),
        ("providers/codex/provider.py", 'args += ["-m", model]', 'args += []', "Commands.test_codex_resume_model_effort"),
        ("providers/claude/provider.py", '"--tools", ""', '"--tools", "Bash"', "Commands.test_claude_chat_only_zero_tools"),
        ("providers/claude/provider.py", 'or "--dangerously-skip-permissions"', 'or "--permission-mode acceptEdits"', "Commands.test_claude_unattended_streaming"),
        ("providers/opencode/provider.py", ' or FAILURE.search(text)', '', "Classification.test_opencode_retry_policy"),
        ("providers/opencode/provider.py", 'and not os.environ.get("OPENCODE_CONFIG_CONTENT")', 'and True', "Commands.test_opencode_respects_config"),
        ("neoxider_agents/output.py", 'elif tag in ("item.started", "item.updated", "item.completed"):', 'elif tag in ("item.started", "item.completed"):', "Filters.test_codex_partial_survives_failure"),
        ("neoxider_agents/output.py", 'value = nested or inner.get("message") or value', 'value = value', "Filters.test_nested_error_unwrapped"),
        ("neoxider_agents/output.py", 'line + " " if line == MARK else line', 'line', "Filters.test_answer_cannot_forge_marker"),
        ("neoxider_agents/output.py", 'if not self.claude_streamed:', 'if True:', "Filters.test_claude_delta_no_duplication"),
        ("neoxider_agents/output.py", 'self._set_answer(text)\n                    else:', 'self._append_answer(text)\n                    else:', "Filters.test_kimi_acp_snapshots_replace"),
        ("neoxider_agents/output.py", 'while self.raw_size > LIMIT and self.raw:', 'while False:', "Filters.test_raw_memory_bounded"),
        ("neoxider_agents/acp.py", 'if allows and not self.chat_only else', 'if allows else', "ACPTransport.test_chat_permission_denied"),
        ("neoxider_agents/providers.py", ' and target.name.lower() != "node.exe"', '', "NativeLaunchers.test_node_js_unwrapped"),
        ("neoxider_agents/output.py", 'stream.write(text)\n            self.answer_path = path', 'stream.write(text[-LIMIT:])\n            self.answer_path = path', "Filters.test_large_codex_answer_replayed_exactly"),
        ("providers/opencode/provider.py", 'args += ["--dir", str(cwd)]', 'args += []', "Commands.test_opencode_directory_explicit"),
        ("providers/opencode/provider.py", 'dest.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")', 'pass', "Commands.test_opencode_chat_only_places_config_where_pinned_cli_looks"),
        ("providers/kimi/provider.py", '        executable(self.engine)\n        args = [sys.executable', '        args = [sys.executable', "Commands.test_kimi_missing_cli_preflight"),
    ]
    results = []
    with tempfile.TemporaryDirectory(dir=base, prefix="mutation-") as temp:
        copy = Path(temp)
        assert str(copy.resolve()).startswith(str(base.resolve()))
        for directory in ("providers", "neoxider_agents"):
            shutil.copytree(ROOT / directory, copy / directory, ignore=shutil.ignore_patterns("__pycache__"))
        (copy / "tests").mkdir()
        shutil.copy2(__file__, copy / "tests/test_providers_core.py")
        shutil.copy2(ROOT / "activity.py", copy / "activity.py")
        for number, (file, before, after, selected) in enumerate(defects, 1):
            target = copy / file
            original = target.read_text(encoding="utf-8")
            if before not in original:
                raise AssertionError("mutation no longer matches source: " + file + " " + before)
            target.write_text(original.replace(before, after, 1), encoding="utf-8")
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run([sys.executable, str(copy / "tests/test_providers_core.py"), selected],
                                    cwd=copy, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    timeout=30, **hidden_options())
            target.write_text(original, encoding="utf-8")
            killed = result.returncode != 0 and b"FAILED" in result.stdout
            record = {"number": number, "file": file, "test": selected, "caught": killed,
                      "output": result.stdout.decode("utf-8", "replace")[-1500:]}
            results.append(record)
            print("%02d %s %s" % (number, "CAUGHT" if killed else "MISSED", selected))
    path = base / "planted-defects.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("%s/%s planted provider defects caught; evidence: %s" % (sum(item["caught"] for item in results), len(results), path))
    return 0 if all(item["caught"] for item in results) else 1


if __name__ == "__main__":
    if "--prove-defects" in sys.argv:
        sys.exit(prove_defects())
    unittest.main()
