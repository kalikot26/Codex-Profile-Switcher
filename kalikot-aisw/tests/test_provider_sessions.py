from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "gui"))

import provider_sessions as sessions  # noqa: E402
from provider_engine import ProviderError  # noqa: E402


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(sessions, "CACHE_DIR", Path(self.tmp.name) / "cache")
        patcher.start()
        self.addCleanup(patcher.stop)

    @mock.patch("provider_sessions.subprocess.Popen")
    @mock.patch("provider_sessions.shutil.which")
    @mock.patch("provider_sessions.validate_cli", return_value=(r"C:\bin\claude.exe", "2.1.252"))
    def test_claude_launcher_sets_profile_env_only_in_child_script(
        self, validate: mock.Mock, which: mock.Mock, popen: mock.Mock
    ) -> None:
        which.return_value = None
        original = os.environ.get("CLAUDE_CONFIG_DIR")
        profile = Path(self.tmp.name) / "profiles" / "claude" / "work"
        sessions.launch_cli("claude", "work", "Claude: work", profile_dir=profile)
        script = (sessions.CACHE_DIR / "instances" / "claude" / "work" / "_session.ps1").read_text()
        self.assertIn("CLAUDE_CONFIG_DIR", script)
        self.assertIn(str(profile), script)
        self.assertEqual(os.environ.get("CLAUDE_CONFIG_DIR"), original)

    @mock.patch("provider_sessions.shutil.which", return_value=None)
    def test_resolves_official_antigravity_windows_install_path(self, which: mock.Mock) -> None:
        local = Path(self.tmp.name) / "LocalAppData"
        agy = local / "agy" / "bin" / "agy.exe"
        agy.parent.mkdir(parents=True)
        agy.write_bytes(b"test")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(local)}):
            self.assertEqual(sessions.resolve_cli("antigravity"), str(agy))

    @mock.patch("provider_sessions.cli_version", return_value="2.1.100 (Claude Code)")
    @mock.patch("provider_sessions.resolve_cli", return_value=r"C:\bin\claude.exe")
    def test_old_claude_is_rejected(self, resolve: mock.Mock, version: mock.Mock) -> None:
        with self.assertRaisesRegex(ProviderError, "2.1.210"):
            sessions.validate_cli("claude")

    @mock.patch("provider_sessions.subprocess.Popen")
    @mock.patch("provider_sessions.shutil.which", return_value=None)
    @mock.patch("provider_sessions.validate_cli", return_value=(r"C:\bin\agy.exe", "1.2.7"))
    def test_login_can_finish_when_credential_probe_succeeds(
        self, validate: mock.Mock, which: mock.Mock, popen: mock.Mock
    ) -> None:
        probe = mock.Mock(return_value=True)
        sessions.run_login("antigravity", "work", success_probe=probe)
        probe.assert_called_once()

    @mock.patch("provider_sessions.time.sleep")
    @mock.patch("provider_sessions.time.monotonic", side_effect=[0.0, 0.0, 10.0])
    @mock.patch("provider_sessions.subprocess.run")
    @mock.patch("provider_sessions.antigravity_pids", side_effect=[[10], [10]])
    def test_antigravity_stop_fails_closed_when_process_survives(
        self, pids: mock.Mock, run: mock.Mock, monotonic: mock.Mock, sleep: mock.Mock
    ) -> None:
        with self.assertRaisesRegex(ProviderError, "credentials were not changed"):
            sessions.stop_all_antigravity()

    @mock.patch("provider_sessions.time.sleep")
    @mock.patch("provider_sessions.subprocess.run")
    @mock.patch("provider_sessions.antigravity_pids", side_effect=[[10, 11], []])
    def test_antigravity_stop_proves_all_processes_gone(
        self, pids: mock.Mock, run: mock.Mock, sleep: mock.Mock
    ) -> None:
        sessions.stop_all_antigravity()
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
