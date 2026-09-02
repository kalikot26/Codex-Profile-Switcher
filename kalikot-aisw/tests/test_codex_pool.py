from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "gui"))

import codex_pool  # noqa: E402


def make_probe(spec: dict) -> object:
    """Injectable fake probe: name -> usage dict, defaulting to a paid plan."""
    def probe(name: str, home: Path) -> dict:
        entry = spec.get(name, {})
        return {
            "five_hour_pct": entry.get("five"),
            "weekly_pct": entry.get("weekly"),
            "error": entry.get("error"),
            "plan": entry.get("plan", "pro"),
            "email": entry.get("email", f"{name}@example.com"),
        }
    return probe


class PoolTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.cache = root / "cache"
        self.aisw = root / "aisw"
        self.codex = root / "codex"
        self.bin = root / "bin"
        self.instances = self.cache / "instances"
        self.order_file = self.cache / "codex-pool-order.json"

        patcher = mock.patch.multiple(
            codex_pool,
            CACHE_DIR=self.cache,
            INSTANCES_DIR=self.instances,
            ORDER_FILE=self.order_file,
            AISW_HOME=self.aisw,
            CODEX_HOME=self.codex,
            LOCAL_BIN=self.bin,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_store(self, names, with_auth: bool = True) -> None:
        base = self.aisw / "profiles" / "codex"
        for name in names:
            profile = base / name
            profile.mkdir(parents=True, exist_ok=True)
            if with_auth:
                (profile / "auth.json").write_text(
                    json.dumps({"account": name}), encoding="utf-8")

    def write_order(self, payload: dict) -> None:
        self.order_file.parent.mkdir(parents=True, exist_ok=True)
        self.order_file.write_text(json.dumps(payload), encoding="utf-8")

    def read_order(self) -> dict:
        return json.loads(self.order_file.read_text(encoding="utf-8"))


class PoolListTests(PoolTestBase):
    def test_first_use_seeds_all_stored_profiles_sorted(self) -> None:
        self.make_store(["Anh", "004", "huyn", "Nhan"])
        self.assertFalse(self.order_file.exists())
        self.assertEqual(codex_pool.pool_list(), ["004", "Anh", "Nhan", "huyn"])

    def test_pool_list_merges_missing_stored_names(self) -> None:
        self.make_store(["a", "b", "c"])
        self.write_order({"order": ["c", "a"]})
        # File order preserved; the stored-but-missing name is appended.
        self.assertEqual(codex_pool.pool_list(), ["c", "a", "b"])

    def test_pool_view_reflects_stored_usage_and_marks_unranked(self) -> None:
        self.make_store(["a", "b"])
        self.write_order({
            "order": ["a", "b"],
            "usage": {"a": {"five_hour_pct": 20, "weekly_pct": 60, "plan": "pro"}},
        })
        rows = codex_pool.pool_view()
        self.assertEqual([r["name"] for r in rows], ["a", "b"])
        self.assertEqual(rows[0]["min_remaining"], 20)
        self.assertIsNone(rows[1]["min_remaining"])  # b has no stored probe


class EnsureInstanceTests(PoolTestBase):
    def test_copies_auth_once_and_never_overwrites_existing_instance_auth(self) -> None:
        self.make_store(["alpha"])
        home = codex_pool.ensure_instance("alpha")
        instance_auth = home / "auth.json"
        self.assertTrue(instance_auth.is_file())
        self.assertEqual(json.loads(instance_auth.read_text()), {"account": "alpha"})

        # Simulate an in-instance token refresh, then re-run ensure_instance.
        instance_auth.write_text(json.dumps({"account": "alpha", "refreshed": True}),
                                 encoding="utf-8")
        codex_pool.ensure_instance("alpha")
        self.assertEqual(
            json.loads(instance_auth.read_text()),
            {"account": "alpha", "refreshed": True},  # never clobbered by the store
        )

    def test_writes_marked_minimal_config_never_copying_base(self) -> None:
        self.make_store(["alpha"])
        # A base config exists but must NOT be copied — it routes through the proxy.
        self.codex.mkdir(parents=True, exist_ok=True)
        (self.codex / "config.toml").write_text("model = 'x'", encoding="utf-8")
        home = codex_pool.ensure_instance("alpha")
        config = (home / "config.toml").read_text(encoding="utf-8")
        self.assertIn("codex-pool minimal config", config)
        self.assertIn('preferred_auth_method = "chatgpt"', config)
        self.assertNotIn("model = 'x'", config)  # base config never copied in

    def test_overwrites_unmarked_config(self) -> None:
        self.make_store(["alpha"])
        home = codex_pool.ensure_instance("alpha")
        config_path = home / "config.toml"
        # A stale unmarked copy (e.g. a proxy-routed base config) gets replaced.
        config_path.write_text("model = 'stale'\n", encoding="utf-8")
        codex_pool.ensure_instance("alpha")
        config = config_path.read_text(encoding="utf-8")
        self.assertIn("codex-pool minimal config", config)
        self.assertNotIn("stale", config)

    def test_preserves_marked_config(self) -> None:
        self.make_store(["alpha"])
        home = codex_pool.ensure_instance("alpha")
        config_path = home / "config.toml"
        # A marked config (possibly hand-tuned) is left untouched on re-seed.
        marked = ('# codex-pool minimal config (managed)\n'
                  'preferred_auth_method = "chatgpt"\nmodel = "gpt-5"\n')
        config_path.write_text(marked, encoding="utf-8")
        codex_pool.ensure_instance("alpha")
        self.assertEqual(config_path.read_text(encoding="utf-8"), marked)


class RankTests(PoolTestBase):
    def test_sorts_by_min_remaining_descending(self) -> None:
        self.make_store(["a", "b", "c"])
        probe = make_probe({
            "a": {"five": 10, "weekly": 80},   # min 10
            "b": {"five": 90, "weekly": 50},   # min 50
            "c": {"five": 30, "weekly": 30},   # min 30
        })
        result = codex_pool.pool_rank(probe=probe)
        self.assertEqual([r["name"] for r in result["order"]], ["b", "c", "a"])
        self.assertEqual(self.read_order()["order"], ["b", "c", "a"])
        self.assertEqual(result["excluded_free"], [])

    def test_errored_accounts_sink_to_end_preserving_order(self) -> None:
        self.make_store(["a", "b", "c", "d"])
        probe = make_probe({
            "a": {"error": "boom"},
            "b": {"five": 40, "weekly": 40},   # min 40
            "c": {"error": "kaboom"},
            "d": {"five": 70, "weekly": 90},   # min 70
        })
        result = codex_pool.pool_rank(probe=probe)
        # Usable sorted desc (d, b), then errored in original order (a, c).
        self.assertEqual([r["name"] for r in result["order"]], ["d", "b", "a", "c"])

    def test_order_file_write_is_atomic_no_tmp_residue(self) -> None:
        self.make_store(["a", "b"])
        codex_pool.pool_rank(probe=make_probe({"a": {"five": 10}, "b": {"five": 20}}))
        self.assertTrue(self.order_file.is_file())
        self.assertEqual(list(self.order_file.parent.glob("*.tmp")), [])
        json.loads(self.order_file.read_text(encoding="utf-8"))  # parses


class FreePlanTests(PoolTestBase):
    def test_free_account_excluded_recorded_and_absent_from_order(self) -> None:
        self.make_store(["alpha", "beta", "gamma"])
        probe = make_probe({
            "alpha": {"plan": "Free", "five": 90, "weekly": 90},
            "beta": {"plan": "pro", "five": 40, "weekly": 40},
            "gamma": {"plan": "pro", "five": 70, "weekly": 70},
        })
        result = codex_pool.pool_rank(probe=probe)

        self.assertEqual([r["name"] for r in result["excluded_free"]], ["alpha"])
        self.assertEqual([r["name"] for r in result["order"]], ["gamma", "beta"])

        stored = self.read_order()
        self.assertEqual(stored["order"], ["gamma", "beta"])
        self.assertEqual(stored["excluded_free"], ["alpha"])
        self.assertEqual(stored["usage"]["alpha"]["plan"], "Free")  # recorded, not deleted
        # pool_list keeps the free account out even though it is a stored profile.
        self.assertNotIn("alpha", codex_pool.pool_list())

    def test_non_free_accounts_are_all_ranked(self) -> None:
        self.make_store(["a", "b"])
        probe = make_probe({
            "a": {"plan": "Team", "five": 30},
            "b": {"plan": "Pro", "five": 60},
        })
        result = codex_pool.pool_rank(probe=probe)
        self.assertEqual(result["excluded_free"], [])
        self.assertEqual([r["name"] for r in result["order"]], ["b", "a"])

    def test_previously_excluded_free_account_restored_when_paid(self) -> None:
        self.make_store(["alpha", "beta"])
        codex_pool.pool_rank(probe=make_probe({
            "alpha": {"plan": "free", "five": 90, "weekly": 90},
            "beta": {"plan": "pro", "five": 50, "weekly": 50},
        }))
        self.assertEqual(self.read_order()["excluded_free"], ["alpha"])
        self.assertEqual(self.read_order()["order"], ["beta"])

        # Plan changes to paid — a re-rank must re-probe and restore alpha.
        result = codex_pool.pool_rank(probe=make_probe({
            "alpha": {"plan": "pro", "five": 90, "weekly": 90},
            "beta": {"plan": "pro", "five": 50, "weekly": 50},
        }))
        self.assertEqual([r["name"] for r in result["order"]], ["alpha", "beta"])
        self.assertEqual(self.read_order()["excluded_free"], [])


class MoveTests(PoolTestBase):
    def test_move_reorders_and_clamps(self) -> None:
        self.make_store(["a", "b", "c"])
        self.write_order({"order": ["a", "b", "c"]})

        self.assertEqual(codex_pool.pool_move("b", -1), ["b", "a", "c"])
        self.assertEqual(self.read_order()["order"], ["b", "a", "c"])

        # Already at the top: clamped, no change.
        self.assertEqual(codex_pool.pool_move("b", -1), ["b", "a", "c"])

        # Overshoot down: clamped to the last slot.
        self.assertEqual(codex_pool.pool_move("b", 5), ["a", "c", "b"])

        # Unknown name is a no-op.
        self.assertEqual(codex_pool.pool_move("nope", -1), ["a", "c", "b"])

    def test_move_preserves_other_order_file_fields(self) -> None:
        self.make_store(["a", "b"])
        self.write_order({"order": ["a", "b"], "excluded_free": ["z"],
                          "usage": {"a": {"plan": "pro"}}})
        codex_pool.pool_move("b", -1)
        stored = self.read_order()
        self.assertEqual(stored["order"], ["b", "a"])
        self.assertEqual(stored["excluded_free"], ["z"])
        self.assertEqual(stored["usage"]["a"]["plan"], "pro")


class LauncherTests(PoolTestBase):
    def test_install_writes_both_files_with_required_markers(self) -> None:
        ps1_path = codex_pool.pool_install_launcher()
        cmd_path = self.bin / "codex-pool.cmd"
        self.assertEqual(ps1_path, self.bin / "codex-pool.ps1")
        self.assertTrue(ps1_path.is_file())
        self.assertTrue(cmd_path.is_file())

        ps1 = ps1_path.read_text(encoding="utf-8")
        self.assertIn(codex_pool._LIMIT_REGEX, ps1)          # limit regex
        self.assertIn("failing over", ps1)                    # failover note
        self.assertIn("served by", ps1)
        self.assertIn("CODEX_HOME", ps1)                      # isolated home
        self.assertIn("auth.json", ps1)                       # inline auth copy
        self.assertIn(".aisw", ps1)
        self.assertIn(str(self.order_file), ps1)              # injected order path
        # Hotfix parity: stdin-close, non-fatal native stderr, and the
        # pool-managed minimal config replacing the proxy-routed base copy.
        self.assertIn("$null |", ps1)                         # close codex's stdin
        self.assertIn("ErrorActionPreference = 'Continue'", ps1)  # native stderr not fatal
        self.assertIn("codex-pool minimal config", ps1)       # minimal config marker
        self.assertIn("preferred_auth_method", ps1)
        self.assertNotIn("Copy-Item -LiteralPath $BaseConfig", ps1)  # proxy-routed copy gone

        cmd = cmd_path.read_text(encoding="utf-8")
        self.assertIn("codex-pool.ps1", cmd)

    def test_launcher_is_pure_powershell_no_python_dependency(self) -> None:
        ps1 = codex_pool.pool_install_launcher().read_text(encoding="utf-8")
        self.assertNotIn("python", ps1.lower())


if __name__ == "__main__":
    unittest.main()
