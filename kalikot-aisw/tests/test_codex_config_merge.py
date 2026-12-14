from __future__ import annotations

import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gui"))

import app  # noqa: E402

# Codex 26.1209 writes implicit parent tables like these; aisw >= 0.3.12 can't merge them.
CONFIG = (
    'model = "gpt-5"\r\n'
    'cli_auth_credentials_store = "file"\r\n'
    "\r\n"
    "# bundled marketplaces\r\n"
    "[marketplaces.openai-bundled]\r\n"
    'source_type = "local"\r\n'
    "source = '\\\\?\\C:\\Users\\x\\.codex\\.tmp\\bundled-marketplaces\\openai-bundled'\r\n"
    '[plugins."browser@openai-bundled"]\r\n'
    "enabled = true\r\n"
    "[mcp_servers]\r\n"
    "[mcp_servers.node_repl.env]\r\n"
    'X = "1"\r\n'
    "['odd key'.child]\r\n"
    "x = 1"
)
NORMALIZED = (
    CONFIG.replace("[marketplaces.openai-bundled]", "[marketplaces]\r\n[marketplaces.openai-bundled]")
          .replace('[plugins."browser', '[plugins]\r\n[plugins."browser')
          .replace("['odd key'.child]", '["odd key"]\r\n[\'odd key\'.child]')
)


class NormalizeCodexConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.config, self.aisw = root / ".codex" / "config.toml", root / ".aisw"
        self.config.parent.mkdir()
        for name, value in (("CODEX_HOME", self.config.parent), ("AISW_HOME", self.aisw)):
            patcher = mock.patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_adds_only_missing_top_level_headers_and_is_idempotent(self) -> None:
        self.config.write_bytes(CONFIG.encode("utf-8"))
        app._normalize_codex_config()
        self.assertEqual(self.config.read_bytes(), NORMALIZED.encode("utf-8"))
        self.assertEqual(tomllib.loads(NORMALIZED), tomllib.loads(CONFIG))
        backups = list((self.aisw / "live-backups").glob("*/config.toml"))
        self.assertEqual([b.read_bytes() for b in backups], [CONFIG.encode("utf-8")])

        app._normalize_codex_config()                       # second run: no change, no backup
        self.assertEqual(self.config.read_bytes(), NORMALIZED.encode("utf-8"))
        self.assertEqual(len(list((self.aisw / "live-backups").glob("*/config.toml"))), 1)

    def test_ignores_header_lookalikes_inside_multiline_values(self) -> None:
        text = ('developer_instructions = """\n[plugins]\n[plugins.fake]\n"""\n'
                "args = [\n[\"x\"],\n]\n"
                '[plugins."a@b"]\nenabled = true\n')
        self.config.write_bytes(text.encode("utf-8"))
        app._normalize_codex_config()
        self.assertEqual(self.config.read_bytes(),
                         text.replace('[plugins."a@b"]', '[plugins]\n[plugins."a@b"]').encode("utf-8"))

    def test_leaves_invalid_or_unchanged_configs_alone(self) -> None:
        for text in ("model = \n", '[plugins]\n[plugins."a@b"]\nenabled = true\n'):
            self.config.write_bytes(text.encode("utf-8"))
            app._normalize_codex_config()
            self.assertEqual(self.config.read_bytes(), text.encode("utf-8"))
        self.assertFalse((self.aisw / "live-backups").exists())

    def test_sanitizer_sees_quoted_root_key_and_never_writes_invalid_toml(self) -> None:
        text = "'cli_auth_credentials_store' = 'file'\n\n[features]\ncli_auth_credentials_store = 'file'\n"
        self.config.write_bytes(text.encode("utf-8"))
        self.assertTrue(app._sanitize_codex_config())
        self.assertEqual(tomllib.loads(self.config.read_text(encoding="utf-8")),
                         {"cli_auth_credentials_store": "file", "features": {}})

        broken = 'x = """\n[features]\ncli_auth_credentials_store = "file"\n'
        self.config.write_bytes(broken.encode("utf-8"))
        self.assertFalse(app._sanitize_codex_config())
        self.assertEqual(self.config.read_bytes(), broken.encode("utf-8"))

    def test_switch_normalizes_before_calling_aisw(self) -> None:
        self.config.write_bytes(CONFIG.encode("utf-8"))
        seen = []
        with mock.patch.object(app, "run_aisw",
                               side_effect=lambda args: seen.append(self.config.read_bytes())
                               or (0, "", "")) as run:
            self.assertEqual(app._aisw_use_codex("work"), (0, "", ""))
        run.assert_called_once_with(["use", "codex", "work", "--non-interactive", "--quiet"])
        self.assertEqual(seen, [NORMALIZED.encode("utf-8")])


if __name__ == "__main__":
    unittest.main()
