from __future__ import annotations

import json
import hashlib
import io
import base64
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "gui"))

import provider_engine as pe  # noqa: E402
from windows_credentials import (  # noqa: E402
    MemoryCredentialStore,
    _target_candidates,
    _target_encoding,
    target_name,
)


class ProviderEngineBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.aisw = root / "aisw"
        self.user = root / "user"
        self.user.mkdir()
        patcher = mock.patch.multiple(pe, AISW_HOME=self.aisw, USER_HOME=self.user)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = MemoryCredentialStore()
        self.engine = pe.FallbackEngine(self.store)

    def write_config(self, value: dict) -> None:
        self.aisw.mkdir(parents=True, exist_ok=True)
        (self.aisw / "config.json").write_text(json.dumps(value), encoding="utf-8")


class RegistryTests(ProviderEngineBase):
    def test_new_config_has_all_provider_containers(self) -> None:
        config = pe.load_config()
        self.assertEqual(config["version"], 2)
        self.assertIn("claude", config["profiles"])
        self.assertIn("antigravity", config["profiles"])

    def test_unknown_config_keys_survive_write(self) -> None:
        self.write_config({
            "version": 2, "active": {}, "profiles": {},
            "contexts": {"work": {"profiles": {"codex": "c"}}},
            "future_setting": {"keep": True},
        })
        config = pe.load_config()
        pe.save_config(config)
        saved = json.loads((self.aisw / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["future_setting"], {"keep": True})
        self.assertIn("work", saved["contexts"])

    def test_higher_schema_fails_without_rewrite(self) -> None:
        raw = {"version": 9, "active": {}, "profiles": {}, "sentinel": "keep"}
        self.write_config(raw)
        with self.assertRaisesRegex(pe.ProviderError, "newer runtime"):
            pe.load_config()
        self.assertEqual(json.loads((self.aisw / "config.json").read_text()), raw)

    def test_claude_register_requires_credentials(self) -> None:
        with self.assertRaisesRegex(pe.ProviderError, "did not produce credentials"):
            self.engine.register_claude("work")

    def test_claude_profiles_are_isolated_and_registered(self) -> None:
        profile = self.aisw / "profiles" / "claude" / "work"
        profile.mkdir(parents=True)
        (profile / ".credentials.json").write_text('{"oauth":"opaque"}', encoding="utf-8")
        record = self.engine.register_claude("work", "Work Claude")
        self.assertEqual(record.name, "work")
        self.assertTrue(record.credentials_present)
        self.assertEqual(record.label, "Work Claude")

    def test_claude_label_is_detected_from_oauth_metadata(self) -> None:
        profile = self.aisw / "profiles" / "claude" / "work"
        profile.mkdir(parents=True)
        (profile / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"opaque"}}', encoding="utf-8")
        (profile / "oauth-account.json").write_text(
            '{"emailAddress":"Detected@Example.com","organizationUuid":"org"}',
            encoding="utf-8",
        )
        record = self.engine.register_claude("work")
        self.assertEqual(record.label, "detected@example.com")


class AntigravityTests(ProviderEngineBase):
    LIVE_SECRET_A = '{"email":"a@example.com","token":{"refresh_token":"secret-a"}}'
    LIVE_SECRET_B = '{"email":"b@example.com","token":{"refresh_token":"secret-b"}}'

    def set_live(self, secret: str, theme: str) -> None:
        self.store.write("gemini", "antigravity", secret)
        app = self.user / ".gemini" / "antigravity-cli"
        shared = self.user / ".gemini" / "config"
        app.mkdir(parents=True, exist_ok=True)
        shared.mkdir(parents=True, exist_ok=True)
        (app / "settings.json").write_text(json.dumps({"theme": theme}), encoding="utf-8")
        (shared / "projects.json").write_text(json.dumps({"account": theme}), encoding="utf-8")

    def test_import_stores_secret_only_in_managed_keyring(self) -> None:
        self.set_live(self.LIVE_SECRET_A, "a")
        record = self.engine.import_antigravity("a")
        self.assertTrue(record.credentials_present)
        self.assertEqual(record.label, "a@example.com")
        root = self.aisw / "profiles" / "antigravity" / "a"
        self.assertFalse((root / "keyring-secret.json").exists())
        self.assertEqual(self.store.read("aisw", "profile:agy:a"), self.LIVE_SECRET_A)
        combined = "".join(p.read_text(encoding="utf-8") for p in root.rglob("*.json"))
        self.assertNotIn("secret-a", combined)

    def test_duplicate_account_identity_is_rejected(self) -> None:
        self.set_live(self.LIVE_SECRET_A, "a")
        self.engine.import_antigravity("first")
        with self.assertRaisesRegex(pe.ProviderError, "already saved as profile 'first'"):
            self.engine.import_antigravity("duplicate")
        self.assertEqual([row.name for row in self.engine.list_profiles("antigravity")], ["first"])

    def test_clear_live_login_preserves_managed_profile(self) -> None:
        self.set_live(self.LIVE_SECRET_A, "a")
        self.engine.import_antigravity("a")
        self.engine.clear_live_antigravity_login()
        self.assertIsNone(self.store.read("gemini", "antigravity"))
        self.assertEqual(self.store.read("aisw", "profile:agy:a"), self.LIVE_SECRET_A)

    def test_switch_replaces_live_state_and_marks_active(self) -> None:
        self.set_live(self.LIVE_SECRET_A, "a")
        self.engine.import_antigravity("a")
        self.set_live(self.LIVE_SECRET_B, "b")
        self.engine.import_antigravity("b")
        self.engine.switch_antigravity("a")
        self.assertEqual(self.store.read("gemini", "antigravity"), self.LIVE_SECRET_A)
        settings = json.loads((self.user / ".gemini" / "antigravity-cli" / "settings.json").read_text())
        self.assertEqual(settings["theme"], "a")
        self.assertEqual(pe.load_config()["active"]["antigravity"], "a")

    def test_sync_refuses_different_identity(self) -> None:
        self.set_live(self.LIVE_SECRET_A, "a")
        self.engine.import_antigravity("a")
        self.engine.mark_active("antigravity", "a")
        self.set_live(self.LIVE_SECRET_B, "b")
        self.assertFalse(self.engine.sync_active_antigravity())
        self.assertEqual(self.store.read("aisw", "profile:agy:a"), self.LIVE_SECRET_A)

    def test_remove_creates_backup_and_deletes_managed_secret(self) -> None:
        self.set_live(self.LIVE_SECRET_A, "a")
        self.engine.import_antigravity("a")
        backup = self.engine.remove("antigravity", "a")
        self.assertTrue(backup.is_dir())
        self.assertIsNone(self.store.read("aisw", "profile:agy:a"))


class ContractTests(unittest.TestCase):
    def test_windows_target_matches_keyring_rs(self) -> None:
        self.assertEqual(target_name("gemini", "antigravity"), "antigravity.gemini")
        self.assertEqual(target_name("aisw", "profile:agy:work"), "profile:agy:work.aisw")

    def test_antigravity_reads_go_keyring_target_and_uses_utf8(self) -> None:
        self.assertEqual(
            _target_candidates("gemini", "antigravity"),
            ("gemini:antigravity", "antigravity.gemini"),
        )
        self.assertEqual(_target_encoding("gemini:antigravity"), "utf-8")
        self.assertEqual(_target_encoding("profile:agy:work.aisw"), "utf-8")

    def test_semver_parser(self) -> None:
        self.assertEqual(pe.parse_semver("v0.3.10"), (0, 3, 10))
        self.assertEqual(pe.parse_semver("2.1.252 (Claude Code)"), (2, 1, 252))

    def test_antigravity_identity_comes_from_id_token_claims(self) -> None:
        payload = base64.urlsafe_b64encode(
            json.dumps({"sub": "account-1", "email": "person@example.com"}).encode()
        ).decode().rstrip("=")
        one = json.dumps({"token": {"access_token": "one"}, "id_token": f"x.{payload}.x"})
        two = json.dumps({"token": {"access_token": "two"}, "id_token": f"y.{payload}.y"})
        self.assertEqual(pe.FallbackEngine._secret_identity(one),
                         pe.FallbackEngine._secret_identity(two))
        self.assertEqual(pe._find_email(json.loads(one)), "person@example.com")

    @mock.patch("provider_engine._run_json")
    def test_runtime_falls_back_on_malformed_capabilities(self, run: mock.Mock) -> None:
        run.side_effect = [(0, {"version": "0.3.10"}, ""), (0, {"tools": {}}, "")]
        result = pe.probe_runtime(["aisw"])
        self.assertEqual(result.mode, "fallback")

    @mock.patch("provider_engine._run_json")
    def test_runtime_accepts_complete_machine_contract(self, run: mock.Mock) -> None:
        run.side_effect = [
            (0, {"version": "0.3.10"}, ""),
            (0, {"tools": {"claude": {}, "codex": {}, "antigravity": {}}}, ""),
        ]
        result = pe.probe_runtime(["aisw"])
        self.assertEqual(result.mode, "external")


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class UpdaterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.install_dir = Path(self.tmp.name) / "aisw"
        self.asset = b"verified executable bytes"
        self.digest = hashlib.sha256(self.asset).hexdigest()
        self.release = {"tag": "v0.3.10", "asset_url": "https://example.invalid/asset",
                        "sha_url": "https://example.invalid/sha"}

    @mock.patch("provider_engine.probe_runtime")
    @mock.patch("provider_engine.urllib.request.urlopen")
    def test_blocked_runtime_is_retained_without_promotion(self, urlopen: mock.Mock,
                                                           probe: mock.Mock) -> None:
        urlopen.side_effect = [_Response(self.asset), _Response((self.digest + "  aisw.exe\n").encode())]
        probe.return_value = pe.RuntimeProbe("fallback", "0.3.10", (), {}, "WinError 4551")
        receipt = pe.install_release(self.release, self.install_dir)
        self.assertEqual(receipt["status"], "PARTIAL")
        self.assertFalse((self.install_dir / "aisw.exe").exists())
        self.assertTrue(Path(receipt["retained"]).is_file())

    @mock.patch("provider_engine.urllib.request.urlopen")
    def test_checksum_mismatch_never_stages_runtime(self, urlopen: mock.Mock) -> None:
        urlopen.side_effect = [_Response(self.asset), _Response(b"0" * 64)]
        with self.assertRaisesRegex(pe.ProviderError, "SHA-256"):
            pe.install_release(self.release, self.install_dir)
        self.assertFalse(self.install_dir.exists() and any(self.install_dir.glob("*.exe")))

    @mock.patch("provider_engine.probe_runtime")
    @mock.patch("provider_engine.urllib.request.urlopen")
    def test_verified_runtime_promotes_and_keeps_rollback(self, urlopen: mock.Mock,
                                                          probe: mock.Mock) -> None:
        urlopen.side_effect = [_Response(self.asset), _Response((self.digest + "  aisw.exe\n").encode())]
        probe.return_value = pe.RuntimeProbe("external", "0.3.10", (), {"tools": {}})
        self.install_dir.mkdir(parents=True)
        (self.install_dir / "aisw.exe").write_bytes(b"old")
        receipt = pe.install_release(self.release, self.install_dir)
        self.assertEqual(receipt["status"], "PASS")
        self.assertEqual((self.install_dir / "aisw.exe").read_bytes(), self.asset)
        self.assertEqual(Path(receipt["rollback"]).read_bytes(), b"old")


if __name__ == "__main__":
    unittest.main()
