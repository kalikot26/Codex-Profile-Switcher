"""Usage-ranked multi-account headless Codex pool (v1: codex-pool).

Self-contained and tkinter-free so it can be tested without a display server.
Each pool account runs under its own isolated ``CODEX_HOME`` instance (seeded
from the read-only aisw credential store), so multiple accounts coexist with
zero token conflicts — exactly like ``app._prepare_instance_home`` but without
ever overwriting an instance's own (possibly refreshed) ``auth.json``.

The order file (``codex-pool-order.json``) records the run order, the last
usage probe per account, and the accounts excluded because they are on a free
plan. The PowerShell launcher iterates ``order`` only, so free accounts are
skipped automatically and the stored profiles are never touched.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from account_data import (
    AppServerProtocolError,
    _redact_error,
    find_codex_app_server,
    run_codex_app_server,
)

# --- Paths (module-level so tests can patch them) --------------------------
# Mirrors app.py:58-67. Every function reads these at call time, so patching
# the module global redirects the whole layer at a temp home.
CACHE_DIR     = Path.home() / ".kalikot-profile-switcher"
INSTANCES_DIR = CACHE_DIR / "instances"
ORDER_FILE    = CACHE_DIR / "codex-pool-order.json"
CODEX_HOME    = Path.home() / ".codex"
AISW_HOME     = Path.home() / ".aisw"
LOCAL_BIN     = Path.home() / ".local" / "bin"

LAUNCHER_PS1_NAME = "codex-pool.ps1"
LAUNCHER_CMD_NAME = "codex-pool.cmd"

_FREE_RE = re.compile(r"free", re.IGNORECASE)

# The launcher's limit-detection regex, shared verbatim by the ps1 below. Kept
# as a named constant so a test can pin exactly what the CLI output is scanned
# for on failover.
_LIMIT_REGEX = (
    r"(?i)(usage|rate).{0,20}limit|limit (reached|hit)|"
    r"out of (usage|quota)|hit your usage|\b429\b"
)

# Self-contained PowerShell launcher — pure PowerShell, no python dependency.
# @@ORDERJSON@@ is replaced with the absolute order-file path at install time.
# For each account in the order it inlines the instance-home preparation (mkdir
# + copy the stored auth.json if the instance lacks one + write the pool-managed
# minimal config), points CODEX_HOME at that instance, and runs codex
# with all args passed through. A usage/rate-limit-looking result fails over to
# the next account; any other result is returned as-is, never masked.
_LAUNCHER_PS1 = r"""# codex-pool.ps1 — run codex across a usage-ranked pool of isolated logins.
$ErrorActionPreference = 'Stop'
$OrderJson = '@@ORDERJSON@@'
$LimitRe = '""" + _LIMIT_REGEX + r"""'

$UserHome    = $env:USERPROFILE
$AiswCodex   = Join-Path $UserHome '.aisw\profiles\codex'
$BaseConfig  = Join-Path $UserHome '.codex\config.toml'
$InstancesDir = Join-Path (Split-Path -Parent $OrderJson) 'instances'

# Resolve codex: %APPDATA%\npm\codex.cmd first (not reliably on PATH), else PATH.
$Codex = Join-Path $env:APPDATA 'npm\codex.cmd'
if (-not (Test-Path -LiteralPath $Codex)) {
    $found = Get-Command 'codex.cmd' -ErrorAction SilentlyContinue
    if (-not $found) { $found = Get-Command 'codex' -ErrorAction SilentlyContinue }
    if ($found) { $Codex = $found.Source } else { $Codex = 'codex' }
}

$accounts = @()
if (Test-Path -LiteralPath $OrderJson) {
    try {
        $data = Get-Content -Raw -LiteralPath $OrderJson | ConvertFrom-Json
        if ($data.order) { $accounts = @($data.order) }
    } catch { }
}
if ($accounts.Count -eq 0) {
    [Console]::Error.WriteLine("codex-pool: no pool accounts configured")
    exit 1
}

$lastOutput = ''
$lastCode = 0
foreach ($name in $accounts) {
    # Ensure this account's isolated CODEX_HOME instance (best-effort).
    $instance = Join-Path $InstancesDir $name
    if (-not (Test-Path -LiteralPath $instance)) {
        New-Item -ItemType Directory -Path $instance -Force -ErrorAction SilentlyContinue | Out-Null
    }
    $instAuth = Join-Path $instance 'auth.json'
    if (-not (Test-Path -LiteralPath $instAuth)) {
        $srcAuth = Join-Path (Join-Path $AiswCodex $name) 'auth.json'
        if (Test-Path -LiteralPath $srcAuth) {
            Copy-Item -LiteralPath $srcAuth -Destination $instAuth -ErrorAction SilentlyContinue
        }
    }
    # Pool instances use a MINIMAL config: direct OpenAI with this instance's own
    # auth.json. Copying the base config routes through the local opencodex proxy
    # (127.0.0.1:10100) and bypasses per-account auth entirely.
    $instConfig = Join-Path $instance 'config.toml'
    $poolConfig = "# codex-pool minimal config (managed - do not point at a proxy)`npreferred_auth_method = `"chatgpt`"`n"
    $current = if (Test-Path -LiteralPath $instConfig) { Get-Content -LiteralPath $instConfig -Raw -ErrorAction SilentlyContinue } else { '' }
    if ($current -notmatch 'codex-pool minimal config') {
        Set-Content -LiteralPath $instConfig -Value $poolConfig -NoNewline -ErrorAction SilentlyContinue
    }

    $env:CODEX_HOME = $instance
    # Native stderr must not throw under 'Stop' (codex writes progress to stderr).
    $eap = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $lastOutput = ($null | & $Codex @args 2>&1 | Out-String)
    $lastCode = $LASTEXITCODE
    $ErrorActionPreference = $eap
    if ($lastOutput -match $LimitRe) {
        [Console]::Error.WriteLine("codex-pool: '$name' limit hit, failing over")
        continue
    }
    [Console]::Error.WriteLine("codex-pool: served by '$name'")
    [Console]::Out.Write($lastOutput)
    exit $lastCode
}
[Console]::Error.WriteLine("codex-pool: all accounts exhausted")
[Console]::Out.Write($lastOutput)
exit $lastCode
"""

_LAUNCHER_CMD = (
    '@powershell -NoProfile -ExecutionPolicy Bypass '
    '-File "%~dp0codex-pool.ps1" %*\r\n'
)


# --- json helpers (atomic, same-dir .tmp + os.replace) ---------------------

def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _atomic_write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _str_list(value: Any) -> list[str]:
    return [str(item) for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _stored_profiles() -> list[str]:
    """Names of the stored aisw Codex profiles, sorted."""
    base = AISW_HOME / "profiles" / "codex"
    try:
        return sorted(entry.name for entry in base.iterdir() if entry.is_dir())
    except OSError:
        return []


def _is_free(plan: Any) -> bool:
    return isinstance(plan, str) and _FREE_RE.search(plan) is not None


def _min_remaining(five: Any, weekly: Any) -> Optional[float]:
    vals = [
        float(v) for v in (five, weekly)
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    return min(vals) if vals else None


def _row(name: str, probe_result: dict[str, Any]) -> dict[str, Any]:
    five = probe_result.get("five_hour_pct")
    weekly = probe_result.get("weekly_pct")
    return {
        "name": name,
        "five_hour_pct": five if isinstance(five, (int, float)) and not isinstance(five, bool) else None,
        "weekly_pct": weekly if isinstance(weekly, (int, float)) and not isinstance(weekly, bool) else None,
        "error": probe_result.get("error"),
        "plan": probe_result.get("plan") or "",
        "email": probe_result.get("email") or "",
        "min_remaining": _min_remaining(five, weekly),
    }


# --- public API ------------------------------------------------------------

def pool_list() -> list[str]:
    """Active run order: names from the order file, then any stored profiles
    missing from it (sorted), excluding free-plan accounts.

    First use (file absent) seeds from the stored profiles, sorted.
    """
    data = _load_json(ORDER_FILE)
    excluded = set(_str_list(data.get("excluded_free")))
    order: list[str] = []
    seen = set(excluded)
    for name in _str_list(data.get("order")):
        if name not in seen:
            seen.add(name)
            order.append(name)
    for name in _stored_profiles():
        if name not in seen:
            seen.add(name)
            order.append(name)
    return order


def pool_view() -> list[dict[str, Any]]:
    """Display rows for the active order, using the last stored usage probe."""
    data = _load_json(ORDER_FILE)
    usage = data.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    rows = []
    for name in pool_list():
        entry = usage.get(name)
        rows.append(_row(name, entry if isinstance(entry, dict) else {}))
    return rows


# Pool instances run a MINIMAL config: direct per-account auth via this
# instance's own auth.json. The base ~/.codex/config.toml routes model calls
# through the local opencodex proxy (127.0.0.1:10100), bypassing per-account
# auth — so it is never copied in. The marker lets a re-seed tell a pool-managed
# config (leave it) from a stale base-config copy (overwrite it). Kept byte-for-
# byte identical to what the ps1 launcher writes.
_POOL_CONFIG_MARKER = "codex-pool minimal config"
_POOL_CONFIG = (
    "# codex-pool minimal config (managed - do not point at a proxy)\n"
    'preferred_auth_method = "chatgpt"\n'
)


def ensure_instance(name: str) -> Path:
    """Create / seed an isolated CODEX_HOME for a pool account and return it.

    Copies the stored auth.json in only when the instance has none (never
    overwrites an instance's existing auth.json — it may hold refreshed tokens
    newer than the store) and writes the pool-managed minimal config unless the
    instance's config already carries the pool marker.
    """
    home = INSTANCES_DIR / name
    home.mkdir(parents=True, exist_ok=True)

    dest_auth = home / "auth.json"
    if not dest_auth.exists():
        src_auth = AISW_HOME / "profiles" / "codex" / name / "auth.json"
        if src_auth.exists():
            shutil.copy2(src_auth, dest_auth)

    dest_config = home / "config.toml"
    try:
        current = dest_config.read_text(encoding="utf-8") if dest_config.exists() else ""
    except OSError:
        current = ""
    if _POOL_CONFIG_MARKER not in current:
        try:
            dest_config.write_text(_POOL_CONFIG, encoding="utf-8")
        except OSError:
            pass

    return home


def _default_probe(name: str, home: Path) -> dict[str, Any]:
    """Probe one account's rate limits + plan/email under its own CODEX_HOME."""
    command, error = find_codex_app_server()
    if command is None:
        return {"five_hour_pct": None, "weekly_pct": None, "error": error, "plan": "", "email": ""}
    env = {**os.environ, "CODEX_HOME": str(home)}
    try:
        result = run_codex_app_server(command, env=env)
    except AppServerProtocolError as exc:
        return {
            "five_hour_pct": None, "weekly_pct": None,
            "error": _redact_error(exc), "plan": "", "email": "",
        }
    return {
        "five_hour_pct": result.five_hour["left_percent"] if result.five_hour else None,
        "weekly_pct": result.weekly["left_percent"] if result.weekly else None,
        "error": result.error,
        "plan": result.plan,
        "email": result.email,
    }


def _rank_candidates() -> list[str]:
    """Every account eligible to be (re)ranked: the current order, the
    previously-excluded free accounts (so a plan change can restore them), and
    any stored profile, deduped in that priority order."""
    data = _load_json(ORDER_FILE)
    seen: list[str] = []
    for name in _str_list(data.get("order")) + _str_list(data.get("excluded_free")) + _stored_profiles():
        if name not in seen:
            seen.append(name)
    return seen


def pool_rank(probe: Optional[Callable[[str, Path], dict[str, Any]]] = None) -> dict[str, Any]:
    """Probe every candidate account and rewrite the order file.

    Free-plan accounts are excluded from the active ``order`` and recorded under
    ``excluded_free`` (recoverable, never deleted). The remaining accounts are
    sorted by ``min(five_hour, weekly)`` remaining percent DESCENDING; accounts
    whose probe errored (or returned no usable window) sink to the end preserving
    their relative order. Returns ``{"order": [rows], "excluded_free": [rows]}``.
    """
    if probe is None:
        probe = _default_probe

    rows = [_row(name, probe(name, ensure_instance(name))) for name in _rank_candidates()]

    free = [r for r in rows if _is_free(r["plan"])]
    active = [r for r in rows if not _is_free(r["plan"])]

    def ranked(row: dict[str, Any]) -> bool:
        return row["error"] is None and row["min_remaining"] is not None

    usable = [r for r in active if ranked(r)]
    sunk = [r for r in active if not ranked(r)]
    usable.sort(key=lambda r: r["min_remaining"], reverse=True)  # stable: ties keep input order
    ordered_active = usable + sunk

    _atomic_write(ORDER_FILE, {
        "order": [r["name"] for r in ordered_active],
        "excluded_free": [r["name"] for r in free],
        "ranked_at": _now_iso(),
        "usage": {
            r["name"]: {
                "five_hour_pct": r["five_hour_pct"],
                "weekly_pct": r["weekly_pct"],
                "error": r["error"],
                "plan": r["plan"],
                "email": r["email"],
            }
            for r in rows
        },
    })
    return {"order": ordered_active, "excluded_free": free}


def pool_move(name: str, delta: int) -> list[str]:
    """Reorder ``name`` by ``delta`` within the order file, clamped at the ends.

    Preserves the file's other fields (usage / excluded_free / ranked_at)."""
    order = pool_list()
    if name not in order:
        return order
    index = order.index(name)
    target = max(0, min(len(order) - 1, index + delta))
    if target != index:
        order.insert(target, order.pop(index))
        data = _load_json(ORDER_FILE)
        data["order"] = order
        _atomic_write(ORDER_FILE, data)
    return order


def pool_install_launcher() -> Path:
    """Write both self-contained launcher files into ~\\.local\\bin, returning
    the ps1 path. The absolute order-file path is injected at install time.
    Overwrites any existing launcher."""
    LOCAL_BIN.mkdir(parents=True, exist_ok=True)
    ps1 = LOCAL_BIN / LAUNCHER_PS1_NAME
    ps1.write_text(_LAUNCHER_PS1.replace("@@ORDERJSON@@", str(ORDER_FILE)), encoding="utf-8")
    (LOCAL_BIN / LAUNCHER_CMD_NAME).write_text(_LAUNCHER_CMD, encoding="utf-8")
    return ps1
