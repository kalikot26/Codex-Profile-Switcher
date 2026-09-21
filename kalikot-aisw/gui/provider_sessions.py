"""External CLI discovery, installation, login, and isolated terminal sessions."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from provider_engine import ProviderError, parse_semver


CACHE_DIR = Path.home() / ".kalikot-profile-switcher"
_WINDOWS_HIDE = 0x08000000
_CREATE_NEW_CONSOLE = 0x00000010


def resolve_cli(provider: str) -> Optional[str]:
    names = {
        "codex": ("codex.exe", "codex.cmd", "codex"),
        "claude": ("claude.exe", "claude.cmd", "claude"),
        "antigravity": ("agy.exe", "agy.cmd", "agy"),
    }.get(provider)
    if names is None:
        raise ProviderError("unsupported_provider", f"unsupported provider '{provider}'")
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    candidates: list[Path] = []
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    candidates.extend([
        home / ".local" / "bin",
        local / "agy" / "bin",
        local / "Microsoft" / "WinGet" / "Links",
        local / "Programs" / "Antigravity",
        local / "Programs" / "ClaudeCode",
    ])
    for directory in candidates:
        for name in names:
            path = directory / name
            if path.is_file():
                return str(path)
    return None


def cli_version(provider: str, executable: Optional[str] = None) -> Optional[str]:
    executable = executable or resolve_cli(provider)
    if not executable:
        return None
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True,
                                timeout=10, creationflags=_WINDOWS_HIDE if os.name == "nt" else 0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    text = ((result.stdout or "") + (result.stderr or "")).strip()
    return text.splitlines()[0][:160] if text else None


def validate_cli(provider: str) -> tuple[str, str]:
    executable = resolve_cli(provider)
    version = cli_version(provider, executable)
    if not executable or not version:
        raise ProviderError("cli_missing", f"{provider} CLI is not installed or runnable")
    if provider == "claude":
        try:
            if parse_semver(version) < (2, 1, 210):
                raise ProviderError(
                    "cli_outdated", "Claude Code 2.1.210 or newer is required"
                )
        except ValueError as exc:
            raise ProviderError("invalid_version", "could not determine Claude Code version") from exc
    return executable, version


def install_cli(provider: str) -> str:
    """Run the official installer visibly and verify the resulting binary."""
    if os.name != "nt":
        raise ProviderError("unsupported_platform", "GUI installation is Windows-only")
    if provider == "claude":
        winget = shutil.which("winget.exe") or shutil.which("winget")
        if winget:
            command = [winget, "install", "--id", "Anthropic.ClaudeCode", "--exact",
                       "--accept-source-agreements", "--accept-package-agreements"]
            result = subprocess.run(command, creationflags=_CREATE_NEW_CONSOLE)
        else:
            url = "https://claude.ai/install.ps1"
            result = _download_and_run_installer(url, "claude-install.ps1")
    elif provider == "antigravity":
        url = "https://antigravity.google/cli/install.ps1"
        result = _download_and_run_installer(url, "antigravity-install.ps1")
    else:
        raise ProviderError("unsupported_provider", "this provider has no GUI installer")
    if result.returncode != 0:
        raise ProviderError("install_failed", f"{provider} installer exited with code {result.returncode}")
    # Installers can update PATH for future processes only. Add common paths, then re-resolve.
    _extend_process_path()
    executable, version = validate_cli(provider)
    return f"Installed {provider}: {version} ({executable})"


def _download_and_run_installer(url: str, filename: str) -> subprocess.CompletedProcess[bytes]:
    with tempfile.TemporaryDirectory(prefix="kalikot-cli-install-") as raw_tmp:
        path = Path(raw_tmp) / filename
        request = urllib.request.Request(url, headers={"User-Agent": "KalikotAISW"})
        with urllib.request.urlopen(request, timeout=30) as response:
            path.write_bytes(response.read())
        if not path.read_text(encoding="utf-8", errors="ignore").strip():
            raise ProviderError("install_failed", "official installer download was empty")
        return subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)],
            creationflags=_CREATE_NEW_CONSOLE,
        )


def _extend_process_path() -> None:
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    additions = [
        home / ".local" / "bin",
        local / "agy" / "bin",
        local / "Microsoft" / "WinGet" / "Links",
        local / "Programs" / "Antigravity",
        local / "Programs" / "ClaudeCode",
    ]
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep)
    for path in additions:
        if path.is_dir() and str(path) not in parts:
            parts.insert(0, str(path))
    os.environ["PATH"] = os.pathsep.join(parts)


def _ps_quote(value: str) -> str:
    return value.replace("'", "''")


def _session_dir(provider: str, name: str) -> Path:
    root = CACHE_DIR / "instances" / provider / name
    root.mkdir(parents=True, exist_ok=True)
    return root


def launch_cli(provider: str, name: str, title: str, workspace: Optional[str] = None,
               *, profile_dir: Optional[Path] = None) -> str:
    executable, _ = validate_cli(provider)
    root = _session_dir(provider, name)
    pid_file = root / ".cli.pid"
    try:
        pid_file.unlink()
    except OSError:
        pass
    workspace = workspace or str(Path.home())
    env_lines = ""
    if provider == "claude":
        if profile_dir is None:
            raise ProviderError("profile_missing", "Claude profile directory is required")
        env_lines = f"$env:CLAUDE_CONFIG_DIR = '{_ps_quote(str(profile_dir))}'\n"
    script = root / "_session.ps1"
    script.write_text(
        f"$Host.UI.RawUI.WindowTitle = '{_ps_quote(title)}'\n"
        + env_lines
        + f"$PID | Set-Content -Encoding ascii '{_ps_quote(str(pid_file))}'\n"
        + f"Set-Location '{_ps_quote(workspace)}'\n"
        + f"& '{_ps_quote(executable)}'\n",
        encoding="utf-8",
    )
    args = ["powershell", "-ExecutionPolicy", "Bypass", "-NoExit", "-File", str(script)]
    wt = shutil.which("wt.exe")
    if wt:
        subprocess.Popen([wt, "new-tab", "--title", title, "--suppressApplicationTitle", *args],
                         creationflags=_WINDOWS_HIDE)
    else:
        subprocess.Popen(["cmd", "/c", "start", "", *args])
    return f"Launched {provider} CLI for '{name}'."


def run_login(provider: str, name: str, *, profile_dir: Optional[Path] = None,
              timeout: int = 300,
              success_probe: Optional[Callable[[], bool]] = None) -> None:
    """Open a visible login terminal and wait for its launcher to exit."""
    executable, _ = validate_cli(provider)
    root = _session_dir(provider, name)
    exit_file = root / ".login.exit"
    try:
        exit_file.unlink()
    except OSError:
        pass
    env_line = ""
    command = f"& '{_ps_quote(executable)}'"
    if provider == "claude":
        if profile_dir is None:
            raise ProviderError("profile_missing", "Claude profile directory is required")
        env_line = f"$env:CLAUDE_CONFIG_DIR = '{_ps_quote(str(profile_dir))}'\n"
        command += " auth login"
    script = root / "_login.ps1"
    script.write_text(
        f"$Host.UI.RawUI.WindowTitle = 'Login: {_ps_quote(provider)} / {_ps_quote(name)}'\n"
        + env_line
        + f"{command}\n"
        + f"$LASTEXITCODE | Set-Content -Encoding ascii '{_ps_quote(str(exit_file))}'\n",
        encoding="utf-8",
    )
    args = ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    wt = shutil.which("wt.exe")
    if wt:
        subprocess.Popen([wt, "new-tab", "--title", f"Login: {provider} / {name}", *args],
                         creationflags=_WINDOWS_HIDE)
    else:
        subprocess.Popen(["cmd", "/c", "start", "", *args])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if success_probe is not None and success_probe():
            return
        if exit_file.exists():
            raw = exit_file.read_text(encoding="ascii", errors="ignore").strip()
            if raw not in ("", "0"):
                raise ProviderError("login_failed", f"{provider} login exited with code {raw}")
            return
        time.sleep(0.25)
    raise ProviderError("login_timeout", f"{provider} login timed out after {timeout}s")


def tracked_session_running(provider: str, name: str) -> bool:
    pid_file = _session_dir(provider, name) / ".cli.pid"
    try:
        pid = int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False
    if os.name == "nt":
        result = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                                capture_output=True, text=True, creationflags=_WINDOWS_HIDE)
        return result.returncode == 0 and re.search(fr'"{pid}"', result.stdout) is not None
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_tracked_session(provider: str, name: str) -> bool:
    pid_file = _session_dir(provider, name) / ".cli.pid"
    try:
        pid = int(pid_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return True
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       creationflags=_WINDOWS_HIDE)
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not tracked_session_running(provider, name):
            try:
                pid_file.unlink()
            except OSError:
                pass
            return True
        time.sleep(0.2)
    return False


def antigravity_pids() -> list[int]:
    if os.name != "nt":
        return []
    command = (
        "$p=Get-CimInstance Win32_Process | Where-Object { $_.Name -ieq 'agy.exe' };"
        "@($p | Select-Object -ExpandProperty ProcessId) | ConvertTo-Json -Compress"
    )
    result = subprocess.run(["powershell", "-NoProfile", "-Command", command],
                            capture_output=True, text=True, timeout=12,
                            creationflags=_WINDOWS_HIDE)
    if result.returncode != 0 or not result.stdout.strip():
        return []
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(value, int):
        return [value]
    return [int(item) for item in value if isinstance(item, int)] if isinstance(value, list) else []


def stop_all_antigravity() -> None:
    pids = antigravity_pids()
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       creationflags=_WINDOWS_HIDE)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if not antigravity_pids():
            return
        time.sleep(0.25)
    raise ProviderError("process_still_running", "Antigravity is still running; credentials were not changed")
