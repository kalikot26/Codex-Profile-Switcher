"""Stdlib reimplementation of the `aisw` engine's GUI-consumed CLI surface.

The GUI (``app.py``) shells out to an external ``aisw`` binary for the codex
profile store.  That binary is an unsigned Rust exe now blocked by Windows Smart
App Control (WinError 4551), which silently kills the profile list / switch /
save / rename / remove flow.  This module reimplements exactly the CLI surface
``app.py`` calls, in pure stdlib Python so it runs under the signed system
Python via an ``aisw.cmd`` shim.  tkinter-free and importable for tests.

Store contract (observed from the real ``~/.aisw`` store):
  * ``~/.aisw/config.json`` (v2) is the registry:
        {"version": 2,
         "active":   {"codex": <name|null>, ...},
         "profiles": {"codex": {<name>: {"added_at","auth_method",
                                          "credential_backend","label"}}, ...}}
  * each profile's credentials live at
        ``~/.aisw/profiles/codex/<name>/auth.json``  (opaque bytes)
  * the live Codex credentials are ``~/.codex/auth.json``.

File safety mirrors the sibling modules: atomic same-dir ``.tmp`` + ``os.replace``;
``use`` backs the live auth.json up under ``~/.aisw/live-backups/<ts>/`` before
replacing it; ``remove`` MOVES the profile dir to ``~/.aisw/trash/<ts>-<name>``
(never deletes).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import provider_engine as _providers

# --- Paths (module-level roots so tests can patch them) --------------------
# Everything else derives from these at call time, so patching the two roots
# redirects the whole layer at a temp home (mirrors app.py:69-72).
AISW_HOME  = Path.home() / ".aisw"
CODEX_HOME = Path.home() / ".codex"

_VALID_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _provider_engine() -> _providers.FallbackEngine:
    """Point the shared fallback module at this shim's patchable test roots."""
    _providers.AISW_HOME = AISW_HOME
    _providers.USER_HOME = CODEX_HOME.parent
    return _providers.FallbackEngine()


# --- derived paths ---------------------------------------------------------

def _config_file() -> Path:
    return AISW_HOME / "config.json"


def _profiles_root() -> Path:
    return AISW_HOME / "profiles" / "codex"


def _profile_dir(name: str) -> Path:
    return _profiles_root() / name


def _codex_auth() -> Path:
    return CODEX_HOME / "auth.json"


# --- small helpers ---------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fs_stamp() -> str:
    # filesystem-safe, microsecond-unique
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%fZ")


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _account_id_of(auth_file: Path) -> Optional[str]:
    """account_id from an auth.json, or None (mirrors app.py:_account_id_of)."""
    try:
        d = json.loads(auth_file.read_text(encoding="utf-8"))
        return (d.get("tokens") or {}).get("account_id") or None
    except Exception:
        return None


def _valid_name(name: str) -> bool:
    # trust-boundary guard: reject path traversal / separators
    return bool(_VALID_NAME.fullmatch(name))


def _auth_str(auth_method: Any) -> str:
    """Map the stored ``auth_method`` to the CLI's ``auth`` vocabulary that the
    GUI consumes (Profile.auth; is_api_key := auth == "api_key")."""
    return "api_key" if auth_method == "api_key" else "oauth"


def _auth_method_of(auth_file: Path) -> str:
    """Derive auth_method from a captured auth.json: oauth if it carries an
    account_id token, else api_key when only an OPENAI_API_KEY is present."""
    try:
        d = json.loads(auth_file.read_text(encoding="utf-8"))
    except Exception:
        return "o_auth"
    if (d.get("tokens") or {}).get("account_id"):
        return "o_auth"
    if d.get("OPENAI_API_KEY"):
        return "api_key"
    return "o_auth"


def _stored_profile_names() -> list[str]:
    try:
        return sorted(e.name for e in _profiles_root().iterdir() if e.is_dir())
    except OSError:
        return []


# --- config.json registry --------------------------------------------------

def _read_config() -> dict[str, Any]:
    """Load config.json and normalize the codex-relevant containers in place."""
    cfg = _load_json(_config_file())
    cfg.setdefault("version", 2)
    if not isinstance(cfg.get("active"), dict):
        cfg["active"] = {}
    if not isinstance(cfg.get("profiles"), dict):
        cfg["profiles"] = {}
    if not isinstance(cfg["profiles"].get("codex"), dict):
        cfg["profiles"]["codex"] = {}
    return cfg


def _registry() -> tuple[Optional[str], list[tuple[str, dict[str, Any]]]]:
    """(active_codex_name, [(name, meta), ...]) from config.json, falling back
    to a dir scan when config.json is absent/empty so a partially-initialized
    store still lists instead of silently blanking the GUI."""
    cfg = _load_json(_config_file())
    active_map = cfg.get("active") if isinstance(cfg.get("active"), dict) else {}
    active = active_map.get("codex")
    active = active if isinstance(active, str) else None
    profs_map = (cfg.get("profiles") or {}).get("codex") if isinstance(cfg.get("profiles"), dict) else {}
    profs: list[tuple[str, dict[str, Any]]] = []
    if isinstance(profs_map, dict) and profs_map:
        for name, meta in profs_map.items():
            profs.append((name, meta if isinstance(meta, dict) else {}))
    else:
        profs = [(name, {}) for name in _stored_profile_names()]
    return active, profs


# --- error surface ---------------------------------------------------------

def _err(msg: str) -> int:
    sys.stderr.write(msg.rstrip("\n") + "\n")
    return 1


# --- commands --------------------------------------------------------------

def cmd_list(args: argparse.Namespace) -> int:
    active, profs = _registry()
    payload = {
        "codex": {
            "active": active,
            "profiles": [
                {"name": name, "label": meta.get("label"), "auth": _auth_str(meta.get("auth_method"))}
                for name, meta in profs
            ],
        }
    }
    engine = _provider_engine()
    for provider, output_key in (("claude", "claude"), ("antigravity", "agy")):
        if getattr(args, "tool", None) != provider:
            continue
        rows = engine.list_profiles(provider)
        payload[output_key] = {
            "active": next((row.name for row in rows if row.active), None),
            "profiles": [
                {
                    "name": row.name,
                    "label": row.label,
                    "auth": row.auth_method,
                    "credential_backend": row.credential_backend,
                    "credentials_present": row.credentials_present,
                }
                for row in rows
            ],
        }
    if getattr(args, "tool", None) == "codex":
        payload = {"codex": payload["codex"]}
    elif getattr(args, "tool", None) == "claude":
        payload = {"claude": payload["claude"]}
    elif getattr(args, "tool", None) == "antigravity":
        payload = {"agy": payload["agy"]}
    # --json is the only shape the GUI asks for; emit it unconditionally.
    print(json.dumps(payload))
    return 0


def cmd_version(args: argparse.Namespace) -> int:
    print(json.dumps(_provider_engine().version()))
    return 0


def cmd_capabilities(args: argparse.Namespace) -> int:
    print(json.dumps(_provider_engine().capabilities()))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    return cmd_list(args)


def cmd_verify(args: argparse.Namespace) -> int:
    result = _provider_engine().verify()
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


def cmd_add(args: argparse.Namespace) -> int:
    name = args.name
    if not _valid_name(name):
        return _err(f"aisw add: invalid profile name '{name}'")
    if args.tool == "claude":
        engine = _provider_engine()
        profile = _providers.AISW_HOME / "profiles" / "claude" / name
        profile.mkdir(parents=True, exist_ok=True)
        credentials = profile / ".credentials.json"
        if args.from_live:
            live = CODEX_HOME.parent / ".claude" / ".credentials.json"
            if not live.is_file():
                return _err("aisw add: no live Claude credentials found")
            _atomic_write_bytes(credentials, live.read_bytes())
        else:
            claude = shutil.which("claude.exe") or shutil.which("claude.cmd") or shutil.which("claude")
            if not claude:
                return _err("aisw add: Claude Code CLI not found")
            env = os.environ.copy()
            env["CLAUDE_CONFIG_DIR"] = str(profile)
            result = subprocess.run([claude, "auth", "login"], env=env)
            if result.returncode != 0:
                return _err(f"aisw add: Claude login exited with code {result.returncode}")
        try:
            engine.register_claude(name, getattr(args, "label", None))
        except _providers.ProviderError as exc:
            return _err(f"aisw add: {exc}")
        if not args.quiet:
            print(f"saved claude profile '{name}'")
        return 0
    if args.tool == "antigravity":
        engine = _provider_engine()
        before = engine._capture_antigravity()
        if not args.from_live:
            agy = shutil.which("agy.exe") or shutil.which("agy.cmd") or shutil.which("agy")
            if not agy:
                return _err("aisw add: Antigravity CLI not found")
            result = subprocess.run([agy])
            if result.returncode != 0:
                return _err(f"aisw add: Antigravity login exited with code {result.returncode}")
        try:
            engine.import_antigravity(name, getattr(args, "label", None))
            if not args.from_live:
                engine._restore_live_antigravity(before)
        except _providers.ProviderError as exc:
            if not args.from_live:
                try:
                    engine._restore_live_antigravity(before)
                except Exception:
                    pass
            return _err(f"aisw add: {exc}")
        if not args.quiet:
            print(f"saved antigravity profile '{name}'")
        return 0
    if not args.from_live:
        return _err("aisw add: only --from-live capture is supported")

    live = _codex_auth()
    if not live.is_file():
        return _err(f"aisw add: no live Codex auth.json at {live}")

    dest = _profile_dir(name) / "auth.json"
    # Never silently clobber a DIFFERENT account's store.  The GUI already only
    # re-adds the outgoing profile when live matches it (_live_matches_profile),
    # so this refuse never fires on the GUI's normal flow.
    live_id, store_id = _account_id_of(live), _account_id_of(dest)
    if store_id and live_id and store_id != live_id:
        return _err(
            f"aisw add: refusing to overwrite profile '{name}' — it stores a "
            f"different account than the live Codex login"
        )

    try:
        _atomic_write_bytes(dest, live.read_bytes())
    except OSError as exc:
        return _err(f"aisw add: could not write store auth.json: {exc}")

    # Register / refresh the profile in config.json (does NOT change active).
    cfg = _read_config()
    codex = cfg["profiles"]["codex"]
    prev = codex.get(name) if isinstance(codex.get(name), dict) else {}
    codex[name] = {
        "added_at": prev.get("added_at") or _now_iso(),
        "auth_method": _auth_method_of(dest),
        "credential_backend": "file",
        "label": prev.get("label"),
    }
    _atomic_write_json(_config_file(), cfg)

    if not args.quiet:
        print(f"saved codex profile '{name}' from live")
    return 0


def cmd_use(args: argparse.Namespace) -> int:
    name = args.name
    if not _valid_name(name):
        return _err(f"aisw use: invalid profile name '{name}'")
    if args.tool == "claude":
        try:
            _provider_engine().mark_active("claude", name)
        except _providers.ProviderError as exc:
            return _err(f"aisw use: {exc}")
        if not args.quiet:
            print(f"selected isolated claude profile '{name}'")
        return 0
    if args.tool == "antigravity":
        try:
            _provider_engine().switch_antigravity(name)
        except _providers.ProviderError as exc:
            return _err(f"aisw use: {exc}")
        if not args.quiet:
            print(f"activated antigravity profile '{name}'")
        return 0

    src = _profile_dir(name) / "auth.json"
    if not src.is_file():
        return _err(f"aisw use: profile '{name}' has no stored auth.json")

    live = _codex_auth()
    # Back up the current live auth.json first (recoverable), then install.
    if live.is_file():
        backup = AISW_HOME / "live-backups" / _fs_stamp() / "auth.json"
        try:
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(live, backup)
        except OSError as exc:
            return _err(f"aisw use: could not back up live auth.json: {exc}")

    try:
        _atomic_write_bytes(live, src.read_bytes())
    except OSError as exc:
        return _err(f"aisw use: could not install auth.json: {exc}")

    cfg = _read_config()
    cfg["active"]["codex"] = name
    _atomic_write_json(_config_file(), cfg)

    if not args.quiet:
        print(f"activated codex profile '{name}'")
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    old, new = args.old, args.new
    if not _valid_name(new):
        return _err(f"aisw rename: invalid profile name '{new}'")
    if args.tool != "codex":
        try:
            _provider_engine().rename(args.tool, old, new)
        except _providers.ProviderError as exc:
            return _err(f"aisw rename: {exc}")
        if not args.quiet:
            print(f"renamed {args.tool} profile '{old}' -> '{new}'")
        return 0
    src, dst = _profile_dir(old), _profile_dir(new)
    if not src.is_dir():
        return _err(f"aisw rename: profile '{old}' not found")
    if dst.exists():
        return _err(f"aisw rename: profile '{new}' already exists")

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(src, dst)
    except OSError as exc:
        return _err(f"aisw rename: {exc}")

    cfg = _read_config()
    codex = cfg["profiles"]["codex"]
    if old in codex:
        codex[new] = codex.pop(old)
    if cfg["active"].get("codex") == old:
        cfg["active"]["codex"] = new
    _atomic_write_json(_config_file(), cfg)

    if not args.quiet:
        print(f"renamed codex profile '{old}' -> '{new}'")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    name = args.name
    if not _valid_name(name):
        return _err(f"aisw remove: invalid profile name '{name}'")
    if args.tool != "codex":
        try:
            backup = _provider_engine().remove(args.tool, name)
        except _providers.ProviderError as exc:
            return _err(f"aisw remove: {exc}")
        if not args.quiet:
            print(f"removed {args.tool} profile '{name}' (backup: {backup})")
        return 0
    src = _profile_dir(name)
    if not src.is_dir():
        return _err(f"aisw remove: profile '{name}' not found")

    # MOVE to trash (never delete) so a mistaken removal is recoverable.
    trash = AISW_HOME / "trash" / f"{_fs_stamp()}-{name}"
    try:
        trash.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(trash))
    except OSError as exc:
        return _err(f"aisw remove: {exc}")

    cfg = _read_config()
    cfg["profiles"]["codex"].pop(name, None)
    if cfg["active"].get("codex") == name:
        cfg["active"]["codex"] = None
    _atomic_write_json(_config_file(), cfg)

    if not args.quiet:
        print(f"removed codex profile '{name}' (moved to {trash})")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    if getattr(args, "json", False):
        print(json.dumps(_provider_engine().doctor()))
        return 0
    active, profs = _registry()
    live = _codex_auth()
    lines = [
        "aisw shim doctor",
        f"aisw home:       {AISW_HOME}  (exists={AISW_HOME.is_dir()})",
        f"config.json:     {_config_file()}  (exists={_config_file().is_file()})",
        f"codex profiles:  {len(profs)}",
        f"active codex:    {active or '(none)'}",
        f"live codex auth: {live}  (exists={live.is_file()})",
    ]
    if active:
        live_id = _account_id_of(live)
        store_id = _account_id_of(_profile_dir(active) / "auth.json")
        lines.append(f"live matches active store: {bool(live_id) and live_id == store_id}")
    try:
        provider_doctor = _provider_engine().doctor()["checks"]
        lines.extend([
            f"claude profiles: {provider_doctor['claude_profiles']}",
            f"antigravity profiles: {provider_doctor['antigravity_profiles']}",
            f"windows keyring: {provider_doctor['windows_keyring']}",
        ])
    except _providers.ProviderError as exc:
        lines.append(f"provider registry: ERROR ({exc.kind})")
    print("\n".join(lines))
    return 0


# --- argument parsing ------------------------------------------------------

def _add_common_flags(p: argparse.ArgumentParser) -> None:
    # Accepted on every subcommand so the GUI's flag ordering always parses.
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--yes", "-y", action="store_true")
    p.add_argument("--json", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aisw", add_help=True)
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list")
    p_list.add_argument("tool", nargs="?", choices=["claude", "codex", "antigravity"])
    _add_common_flags(p_list)
    p_list.set_defaults(func=cmd_list)

    p_add = sub.add_parser("add")
    p_add.add_argument("tool", choices=["claude", "codex", "antigravity"])
    p_add.add_argument("name")
    p_add.add_argument("--from-live", action="store_true")
    p_add.add_argument("--label")
    _add_common_flags(p_add)
    p_add.set_defaults(func=cmd_add)

    p_use = sub.add_parser("use")
    p_use.add_argument("tool", choices=["claude", "codex", "antigravity"])
    p_use.add_argument("name")
    _add_common_flags(p_use)
    p_use.set_defaults(func=cmd_use)

    p_rename = sub.add_parser("rename")
    p_rename.add_argument("tool", choices=["claude", "codex", "antigravity"])
    p_rename.add_argument("old")
    p_rename.add_argument("new")
    _add_common_flags(p_rename)
    p_rename.set_defaults(func=cmd_rename)

    p_remove = sub.add_parser("remove")
    p_remove.add_argument("tool", choices=["claude", "codex", "antigravity"])
    p_remove.add_argument("name")
    _add_common_flags(p_remove)
    p_remove.set_defaults(func=cmd_remove)

    p_doctor = sub.add_parser("doctor")
    _add_common_flags(p_doctor)
    p_doctor.set_defaults(func=cmd_doctor)

    p_status = sub.add_parser("status")
    p_status.add_argument("tool", nargs="?", choices=["claude", "codex", "antigravity"])
    _add_common_flags(p_status)
    p_status.set_defaults(func=cmd_status)

    p_verify = sub.add_parser("verify")
    _add_common_flags(p_verify)
    p_verify.set_defaults(func=cmd_verify)

    p_version = sub.add_parser("version")
    p_version.add_argument("--json", action="store_true")
    p_version.set_defaults(func=cmd_version)

    p_caps = sub.add_parser("capabilities")
    p_caps.add_argument("--json", action="store_true")
    p_caps.set_defaults(func=cmd_capabilities)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except _providers.ProviderError as exc:
        if getattr(args, "json", False):
            print(json.dumps(exc.envelope()))
            return 1
        return _err(str(exc))


if __name__ == "__main__":
    sys.exit(main())
