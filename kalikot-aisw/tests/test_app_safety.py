from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "gui"))

import app  # noqa: E402
import tkinter as tk  # noqa: E402


class AiswParsingTests(unittest.TestCase):
    def test_valid_codex_shape(self) -> None:
        profiles, active = app._parse_aisw_profiles(
            '{"codex":{"active":"a","profiles":[{"name":"a","auth":"oauth"}]}}'
        )
        self.assertEqual(active, "a")
        self.assertEqual([profile.name for profile in profiles], ["a"])

    def test_malformed_json_fails_instead_of_returning_empty(self) -> None:
        with self.assertRaisesRegex(ValueError, "incompatible JSON"):
            app._parse_aisw_profiles("not-json")

    def test_wrong_schema_fails_instead_of_returning_empty(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing codex"):
            app._parse_aisw_profiles('{"claude":{}}')


class StopProofTests(unittest.TestCase):
    @mock.patch("app.time.sleep")
    @mock.patch("app._kill_codex")
    @mock.patch("app._is_codex_running", side_effect=[True, False])
    def test_stop_returns_only_after_process_is_gone(self, running: mock.Mock,
                                                     kill: mock.Mock, sleep: mock.Mock) -> None:
        app._stop_codex_and_prove()
        kill.assert_called_once()
        self.assertEqual(running.call_count, 2)

    @mock.patch("app.time.sleep")
    @mock.patch("app.time.monotonic", side_effect=[0.0, 0.0, 10.0])
    @mock.patch("app._kill_codex")
    @mock.patch("app._is_codex_running", return_value=True)
    def test_stop_fails_closed_when_process_survives(self, running: mock.Mock,
                                                     kill: mock.Mock, monotonic: mock.Mock,
                                                     sleep: mock.Mock) -> None:
        with self.assertRaisesRegex(RuntimeError, "credentials were not changed"):
            app._stop_codex_and_prove(timeout=1)


class UiShapeTests(unittest.TestCase):
    def test_builds_three_provider_tabs(self) -> None:
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        instance = app.ProfileSwitcherApp.__new__(app.ProfileSwitcherApp)
        instance.root = root
        instance.provider_tabs = {}
        instance.active_var = tk.StringVar(root, value="-")
        instance.codex_status_var = tk.StringVar(root, value="-")
        instance.hide_emails = tk.BooleanVar(root, value=False)
        instance.status_var = tk.StringVar(root, value="Ready")
        instance.next_reset_var = tk.StringVar(root, value="")
        instance.notify_enabled = tk.BooleanVar(root, value=False)
        instance._build_ui()
        labels = [instance.notebook.tab(tab, "text") for tab in instance.notebook.tabs()]
        self.assertEqual(labels, ["Codex / ChatGPT", "Claude Code", "Google / Antigravity"])
        google_buttons = [button.cget("text") for button in instance.provider_tabs["antigravity"]["buttons"]]
        self.assertIn("Hello", google_buttons)
        self.assertIn("Launch Active CLI", google_buttons)

    @mock.patch("app.messagebox.askyesno", return_value=True)
    @mock.patch("app.cli_version", return_value=None)
    def test_missing_provider_cli_offers_install(self, version: mock.Mock,
                                                 ask: mock.Mock) -> None:
        instance = app.ProfileSwitcherApp.__new__(app.ProfileSwitcherApp)
        instance.install_provider = mock.Mock()
        self.assertFalse(instance._ensure_provider_cli("antigravity"))
        instance.install_provider.assert_called_once_with("antigravity")

    @mock.patch("app.simpledialog.askstring", return_value="work")
    def test_profile_identity_prompt_does_not_ask_for_label(self, ask: mock.Mock) -> None:
        self.assertEqual(app.ProfileSwitcherApp._ask_profile_identity("Claude Code"), ("work", None))
        ask.assert_called_once()

    @mock.patch("app.launch_provider_cli")
    def test_launch_active_antigravity_requires_matching_identity(self, launch: mock.Mock) -> None:
        instance = app.ProfileSwitcherApp.__new__(app.ProfileSwitcherApp)
        instance._ensure_provider_cli = mock.Mock(return_value=True)
        instance._provider_selected = mock.Mock(return_value=app.ProfileRecord(
            provider="antigravity", name="work", label=None, auth_method="o_auth",
            credential_backend="system_keyring", active=True, credentials_present=True,
        ))
        fallback = mock.Mock()
        fallback._capture_antigravity.return_value.secret = "live"
        fallback._managed_secret.return_value = "managed"
        fallback._secret_identity.side_effect = ["same", "same"]
        instance.provider_engine = mock.Mock(fallback=fallback)
        instance.root = mock.Mock()
        instance.refresh_provider = mock.Mock()
        instance.launch_active_antigravity()
        launch.assert_called_once()

    @mock.patch("app.messagebox.showinfo")
    @mock.patch("app.launch_provider_cli")
    def test_launch_active_antigravity_rejects_inactive_profile(
        self, launch: mock.Mock, info: mock.Mock
    ) -> None:
        instance = app.ProfileSwitcherApp.__new__(app.ProfileSwitcherApp)
        instance._ensure_provider_cli = mock.Mock(return_value=True)
        instance._provider_selected = mock.Mock(return_value=app.ProfileRecord(
            provider="antigravity", name="other", label=None, auth_method="o_auth",
            credential_backend="system_keyring", active=False, credentials_present=True,
        ))
        instance.launch_active_antigravity()
        launch.assert_not_called()
        self.assertIn("not active", info.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
