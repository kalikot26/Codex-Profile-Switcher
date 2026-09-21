from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "gui"))

import aisw_shim  # noqa: E402


def _oauth_auth(account_id: str) -> dict:
    """A minimal oauth-shaped auth.json (only the fields the shim inspects)."""
    return {
        "OPENAI_API_KEY": None,
        "auth_mode": "chatgpt",
        "last_refresh": "2026-09-02T00:00:00Z",
        "tokens": {"account_id": account_id, "access_token": "eyJ." + account_id},
    }


class ShimTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.aisw = root / "aisw"
        self.codex = root / "codex"
        patcher = mock.patch.multiple(
            aisw_shim, AISW_HOME=self.aisw, CODEX_HOME=self.codex
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- fixtures ---------------------------------------------------------
    def write_config(self, active, profiles: dict) -> None:
        cfg = {
            "version": 2,
            "active": {"claude": None, "codex": active, "gemini": None},
            "profiles": {"claude": {}, "codex": profiles},
        }
        self.aisw.mkdir(parents=True, exist_ok=True)
        (self.aisw / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def write_store(self, name: str, account_id: str) -> Path:
        d = self.aisw / "profiles" / "codex" / name
        d.mkdir(parents=True, exist_ok=True)
        auth = d / "auth.json"
        auth.write_text(json.dumps(_oauth_auth(account_id)), encoding="utf-8")
        return auth

    def write_live(self, account_id: str) -> Path:
        self.codex.mkdir(parents=True, exist_ok=True)
        live = self.codex / "auth.json"
        live.write_text(json.dumps(_oauth_auth(account_id)), encoding="utf-8")
        return live

    def cli(self, *argv) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = aisw_shim.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def no_tmp_residue(self) -> bool:
        return not any(p.suffix == ".tmp" for p in Path(self._tmp.name).rglob("*.tmp"))


class ListTests(ShimTestBase):
    def test_version_and_capabilities_machine_contract(self) -> None:
        rc, out, err = self.cli("version", "--json")
        self.assertEqual(rc, 0, err)
        version = json.loads(out)
        self.assertEqual(version["runtime"], "kalikot-python-fallback")
        rc, out, err = self.cli("capabilities", "--json")
        self.assertEqual(rc, 0, err)
        tools = json.loads(out)["tools"]
        self.assertEqual(set(tools), {"claude", "codex", "antigravity"})

    def test_json_schema_exact_keys(self) -> None:
        self.write_config("006", {
            "Huy": {"added_at": "t", "auth_method": "o_auth",
                    "credential_backend": "file", "label": None},
            "006": {"added_at": "t", "auth_method": "o_auth",
                    "credential_backend": "file", "label": None},
        })
        rc, out, err = self.cli("list", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        # top-level shape the GUI's _parse_aisw_profiles consumes
        self.assertEqual(set(data.keys()), {"codex"})
        self.assertEqual(set(data["codex"].keys()), {"active", "profiles"})
        self.assertEqual(data["codex"]["active"], "006")
        names = [p["name"] for p in data["codex"]["profiles"]]
        self.assertEqual(names, ["Huy", "006"])
        for p in data["codex"]["profiles"]:
            self.assertEqual(set(p.keys()), {"name", "label", "auth"})
            self.assertEqual(p["auth"], "oauth")  # o_auth -> oauth
            self.assertIsNone(p["label"])

    def test_api_key_auth_method_maps_to_api_key(self) -> None:
        self.write_config(None, {
            "k": {"auth_method": "api_key", "label": None},
        })
        rc, out, _ = self.cli("list", "--json")
        self.assertEqual(rc, 0)
        prof = json.loads(out)["codex"]["profiles"][0]
        self.assertEqual(prof["auth"], "api_key")

    def test_fallback_dir_scan_when_no_config(self) -> None:
        self.write_store("Anh", "aaa")
        self.write_store("004", "bbb")
        rc, out, _ = self.cli("list", "--json")
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertIsNone(data["codex"]["active"])
        self.assertEqual([p["name"] for p in data["codex"]["profiles"]], ["004", "Anh"])
        self.assertTrue(all(p["auth"] == "oauth" for p in data["codex"]["profiles"]))


class AddTests(ShimTestBase):
    def test_add_captures_live_bytes(self) -> None:
        live = self.write_live("acc-1")
        rc, out, err = self.cli("add", "codex", "Nhan", "--from-live", "--yes",
                                "--non-interactive", "--quiet")
        self.assertEqual(rc, 0, err)
        stored = self.aisw / "profiles" / "codex" / "Nhan" / "auth.json"
        self.assertEqual(stored.read_bytes(), live.read_bytes())
        cfg = json.loads((self.aisw / "config.json").read_text())
        self.assertIn("Nhan", cfg["profiles"]["codex"])
        self.assertEqual(cfg["profiles"]["codex"]["Nhan"]["auth_method"], "o_auth")
        # add never changes the active pointer
        self.assertIsNone(cfg["active"].get("codex"))
        self.assertTrue(self.no_tmp_residue())

    def test_add_missing_live_fails(self) -> None:
        rc, out, err = self.cli("add", "codex", "X", "--from-live", "--yes")
        self.assertNotEqual(rc, 0)
        self.assertIn("no live", err.lower())

    def test_add_refuses_cross_account_clobber(self) -> None:
        self.write_store("Huy", "account-A")
        self.write_live("account-B")
        before = (self.aisw / "profiles" / "codex" / "Huy" / "auth.json").read_bytes()
        rc, out, err = self.cli("add", "codex", "Huy", "--from-live", "--yes")
        self.assertNotEqual(rc, 0)
        self.assertIn("different account", err.lower())
        after = (self.aisw / "profiles" / "codex" / "Huy" / "auth.json").read_bytes()
        self.assertEqual(before, after)  # store untouched

    def test_add_same_account_refresh_allowed_preserves_added_at(self) -> None:
        self.write_store("Huy", "acc-9")
        self.write_config("Huy", {"Huy": {"added_at": "ORIG", "auth_method": "o_auth",
                                          "credential_backend": "file", "label": "mylabel"}})
        self.write_live("acc-9")
        rc, out, err = self.cli("add", "codex", "Huy", "--from-live", "--yes", "--quiet")
        self.assertEqual(rc, 0, err)
        cfg = json.loads((self.aisw / "config.json").read_text())
        self.assertEqual(cfg["profiles"]["codex"]["Huy"]["added_at"], "ORIG")
        self.assertEqual(cfg["profiles"]["codex"]["Huy"]["label"], "mylabel")


class UseTests(ShimTestBase):
    def test_use_installs_backs_up_bytes_intact(self) -> None:
        store = self.write_store("006", "acc-006")
        live = self.write_live("acc-old")
        old_live_bytes = live.read_bytes()
        rc, out, err = self.cli("use", "codex", "006", "--non-interactive", "--quiet")
        self.assertEqual(rc, 0, err)
        # live now equals the store bytes, exactly
        self.assertEqual(live.read_bytes(), store.read_bytes())
        # a recoverable backup of the OLD live auth was written
        backups = list((self.aisw / "live-backups").rglob("auth.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), old_live_bytes)
        # active updated, no .tmp residue
        cfg = json.loads((self.aisw / "config.json").read_text())
        self.assertEqual(cfg["active"]["codex"], "006")
        self.assertTrue(self.no_tmp_residue())

    def test_use_missing_profile_fails(self) -> None:
        self.write_live("acc")
        rc, out, err = self.cli("use", "codex", "ghost", "--quiet")
        self.assertNotEqual(rc, 0)
        self.assertIn("no stored auth", err.lower())

    def test_use_without_prior_live_installs_no_backup(self) -> None:
        store = self.write_store("006", "acc-006")
        rc, out, err = self.cli("use", "codex", "006", "--quiet")
        self.assertEqual(rc, 0, err)
        self.assertEqual((self.codex / "auth.json").read_bytes(), store.read_bytes())
        self.assertFalse((self.aisw / "live-backups").exists())


class RenameTests(ShimTestBase):
    def test_rename_moves_dir_and_migrates_active(self) -> None:
        self.write_store("old", "acc")
        self.write_config("old", {"old": {"auth_method": "o_auth", "label": None}})
        rc, out, err = self.cli("rename", "codex", "old", "new", "--non-interactive")
        self.assertEqual(rc, 0, err)
        self.assertFalse((self.aisw / "profiles" / "codex" / "old").exists())
        self.assertTrue((self.aisw / "profiles" / "codex" / "new" / "auth.json").is_file())
        cfg = json.loads((self.aisw / "config.json").read_text())
        self.assertIn("new", cfg["profiles"]["codex"])
        self.assertNotIn("old", cfg["profiles"]["codex"])
        self.assertEqual(cfg["active"]["codex"], "new")

    def test_rename_missing_fails(self) -> None:
        rc, out, err = self.cli("rename", "codex", "nope", "new", "--non-interactive")
        self.assertNotEqual(rc, 0)
        self.assertIn("not found", err.lower())


class RemoveTests(ShimTestBase):
    def test_remove_moves_to_trash_and_clears_active(self) -> None:
        self.write_store("Thuong", "acc")
        self.write_config("Thuong", {"Thuong": {"auth_method": "o_auth", "label": None}})
        rc, out, err = self.cli("remove", "codex", "Thuong", "--yes", "--non-interactive")
        self.assertEqual(rc, 0, err)
        self.assertFalse((self.aisw / "profiles" / "codex" / "Thuong").exists())
        trashed = list((self.aisw / "trash").glob("*-Thuong/auth.json"))
        self.assertEqual(len(trashed), 1)  # moved, never deleted
        cfg = json.loads((self.aisw / "config.json").read_text())
        self.assertNotIn("Thuong", cfg["profiles"]["codex"])
        self.assertIsNone(cfg["active"]["codex"])

    def test_remove_missing_fails(self) -> None:
        rc, out, err = self.cli("remove", "codex", "ghost", "--yes")
        self.assertNotEqual(rc, 0)
        self.assertIn("not found", err.lower())


class DoctorTests(ShimTestBase):
    def test_doctor_runs(self) -> None:
        self.write_store("006", "acc-006")
        self.write_config("006", {"006": {"auth_method": "o_auth", "label": None}})
        self.write_live("acc-006")
        rc, out, err = self.cli("doctor")
        self.assertEqual(rc, 0, err)
        self.assertIn("aisw shim doctor", out)
        self.assertIn("active codex:    006", out)


if __name__ == "__main__":
    unittest.main()
