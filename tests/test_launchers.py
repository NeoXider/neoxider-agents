#!/usr/bin/env python3
"""Behavioral checks for the cross-shell launchers and installer."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def hidden():
    if os.name != "nt":
        return {}
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": info, "creationflags": subprocess.CREATE_NO_WINDOW}


def find_bash():
    # On Windows prefer Git bash over WSL's bash.exe: WSL bash mangles
    # Windows paths (C:UsersUser...) and cannot run install.sh from a
    # Windows checkout. shutil.which("bash") finds WSL first on PATH.
    if os.name == "nt":
        for base in (
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
            os.environ.get("LOCALAPPDATA"),
        ):
            if not base:
                continue
            suffix = (
                Path("Programs/Git/bin/bash.exe")
                if base == os.environ.get("LOCALAPPDATA")
                else Path("Git/bin/bash.exe")
            )
            candidate = Path(base) / suffix
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("bash")
    if found:
        # Still skip WSL's bash.exe when Git bash exists elsewhere.
        if os.name == "nt" and found.lower().endswith(
            ("system32\\bash.exe", "system32/bash.exe")
        ):
            for base in (
                os.environ.get("ProgramFiles"),
                os.environ.get("ProgramFiles(x86)"),
            ):
                if not base:
                    continue
                candidate = Path(base) / Path("Git/bin/bash.exe")
                if candidate.is_file():
                    return str(candidate)
        return found
    for base in (
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        os.environ.get("LOCALAPPDATA"),
    ):
        if not base:
            continue
        suffix = (
            Path("Programs/Git/bin/bash.exe")
            if base == os.environ.get("LOCALAPPDATA")
            else Path("Git/bin/bash.exe")
        )
        candidate = Path(base) / suffix
        if candidate.is_file():
            return str(candidate)
    return None


BASH = find_bash()


class WindowsLauncherTests(unittest.TestCase):
    def test_gui_launcher_uses_repo_entrypoint(self):
        data = (ROOT / "gui-launcher.bat").read_bytes()
        data.decode("ascii")
        self.assertIn(b'%~dp0bin\\neoxider.cmd', data)
        self.assertNotIn(b".claude/skills", data.lower())
        self.assertNotIn(b".claude\\skills", data.lower())

    @unittest.skipUnless(os.name == "nt" and shutil.which("cmd"), "requires cmd.exe")
    def test_gui_launcher_passes_gui_arguments_and_propagates_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bin").mkdir()
            shutil.copyfile(ROOT / "gui-launcher.bat", root / "gui-launcher.bat")
            (root / "bin" / "neoxider.cmd").write_bytes(
                b"@echo off\r\necho delegated:%*\r\nexit /b 37\r\n"
            )
            result = subprocess.run(
                ["cmd", "/d", "/c", str(root / "gui-launcher.bat")],
                cwd=root,
                env=dict(os.environ, NEOXIDER_GUI_VISIBLE="1"),
                capture_output=True,
                text=True,
                timeout=30,
                **hidden(),
            )
        self.assertEqual(result.returncode, 37, result.stdout + result.stderr)
        self.assertIn("delegated:gui 8765", result.stdout)

    def test_powershell_launcher_is_windows_powershell_safe_ascii(self):
        data = (ROOT / "bin" / "neoxider.ps1").read_bytes()
        data.decode("ascii")
        self.assertNotIn(b"Git\\usr\\bin\\bash.exe", data)

    @unittest.skipUnless(os.name == "nt" and shutil.which("cmd"), "requires cmd.exe")
    def test_cmd_launcher_propagates_failure(self):
        result = subprocess.run(
            ["cmd", "/d", "/c", str(ROOT / "bin" / "neoxider.cmd"), "run", "--invalid-option"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            **hidden(),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unknown option", (result.stdout + result.stderr).lower())

    @unittest.skipUnless(os.name == "nt" and shutil.which("powershell"), "requires Windows PowerShell")
    def test_windows_powershell_launcher_parses_and_propagates_failure(self):
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ROOT / "bin" / "neoxider.ps1"),
                "run", "--invalid-option",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            **hidden(),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unknown option", (result.stdout + result.stderr).lower())

    @unittest.skipUnless(os.name == "nt" and shutil.which("pwsh"), "requires PowerShell 7")
    def test_pwsh_launcher_propagates_failure(self):
        result = subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-File",
                str(ROOT / "bin" / "neoxider.ps1"),
                "run", "--invalid-option",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=60,
            **hidden(),
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unknown option", (result.stdout + result.stderr).lower())


class PosixInstallerTests(unittest.TestCase):
    @unittest.skipUnless(BASH, "requires bash")
    def test_installer_uses_configured_login_shell(self):
        with tempfile.TemporaryDirectory() as temp_home:
            env = os.environ.copy()
            env["HOME"] = temp_home
            env["SHELL"] = "/bin/zsh"
            result = subprocess.run(
                [BASH, str(ROOT / "bin" / "install.sh")],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                **hidden(),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue((Path(temp_home) / ".zshrc").is_file())
            self.assertFalse((Path(temp_home) / ".bashrc").exists())


if __name__ == "__main__":
    unittest.main()
