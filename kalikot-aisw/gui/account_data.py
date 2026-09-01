"""Account metadata and live-usage helpers for Kalikot Profile Switcher.

This module deliberately has no tkinter dependency so its parsing, provider
selection, and refresh decisions can be tested without a display server.
"""
from __future__ import annotations

import base64
import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence


OPENAI_AUTH_CLAIM = "https://api.openai.com/auth"
FIVE_HOUR_MINS = 300
WEEKLY_MINS = 10_080
_WINDOWS_HIDE = 0x08000000
_CODEX_APP_SERVER_CACHE: Optional[list[str]] = None


def _clean_string(value: Any, *, max_length: int) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or len(value) > max_length or any(ord(ch) < 32 for ch in value):
        return ""
    return value


def decode_jwt_payload(token: Any) -> dict[str, Any]:
    """Decode a JWT payload for local display claims, failing closed.

    This intentionally does not verify or use the token for authentication.  It
    only decodes the already-local payload segment, and returns an empty mapping
    for malformed, non-object, or unexpectedly large payloads.
    """
    if not isinstance(token, str) or len(token) > 1_000_000:
        return {}
    parts = token.split(".")
    if len(parts) != 3 or not parts[1] or len(parts[1]) > 750_000:
        return {}
    try:
        encoded = parts[1] + "=" * (-len(parts[1]) % 4)
        raw = base64.b64decode(encoded, altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def auth_display_metadata(auth_data: Any) -> dict[str, str]:
    """Extract non-secret email, plan, and account identity from auth.json data."""
    if not isinstance(auth_data, Mapping):
        return {}
    tokens = auth_data.get("tokens")
    if not isinstance(tokens, Mapping):
        return {}
    claims = decode_jwt_payload(tokens.get("id_token"))
    if not claims:
        return {}

    email = _clean_string(claims.get("email"), max_length=320)
    if email and ("@" not in email or any(ch.isspace() for ch in email)):
        email = ""

    openai_claim = claims.get(OPENAI_AUTH_CLAIM)
    if not isinstance(openai_claim, Mapping):
        openai_claim = {}
    plan = _clean_string(openai_claim.get("chatgpt_plan_type"), max_length=64)
    account_id = _clean_string(tokens.get("account_id"), max_length=256)
    if not account_id:
        account_id = _clean_string(openai_claim.get("chatgpt_account_id"), max_length=256)

    return {
        "email": email,
        "plan": plan,
        "account_id": account_id,
    }


def read_auth_display_metadata(path: Path) -> dict[str, str]:
    """Read display metadata from one auth.json without returning raw tokens."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return auth_display_metadata(data)


def merge_profile_metadata(
    profile_names: Iterable[str],
    existing: Any,
    extracted: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    """Merge fresh auth claims while preserving notes and health/cache fields."""
    result = dict(existing) if isinstance(existing, Mapping) else {}
    for name in profile_names:
        old = result.get(name)
        entry = dict(old) if isinstance(old, Mapping) else {}
        current = extracted.get(name)
        if not isinstance(current, Mapping):
            current = {}
        # Empty values are deliberate: a malformed/replaced auth file must not
        # keep displaying metadata from a different, formerly cached account.
        entry["email"] = _clean_string(current.get("email"), max_length=320)
        entry["plan"] = _clean_string(current.get("plan"), max_length=64)
        entry["account_id"] = _clean_string(current.get("account_id"), max_length=256)
        result[name] = entry
    return result


def load_profile_metadata(
    profile_names: Iterable[str],
    existing: Any,
    profiles_root: Path,
) -> dict[str, Any]:
    """Read every current aisw profile's auth.json and merge display metadata."""
    names = list(profile_names)
    extracted: dict[str, Mapping[str, str]] = {}
    for name in names:
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            extracted[name] = read_auth_display_metadata(
                profiles_root / name / "auth.json"
            )
        else:
            extracted[name] = {}
    return merge_profile_metadata(names, existing, extracted)


@dataclass
class LiveUsageResult:
    provider: Optional[str] = None
    email: str = ""
    plan: str = ""
    five_hour: Optional[dict[str, Any]] = None
    weekly: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    stale: Optional[bool] = None

    @property
    def has_usable_usage(self) -> bool:
        return self.five_hour is not None or self.weekly is not None


class AppServerProtocolError(RuntimeError):
    """A required app-server response was absent, malformed, or an error."""


def _redact_error(value: Any, *, max_length: int = 320) -> str:
    text = _clean_string(str(value) if value is not None else "", max_length=4_000)
    if not text:
        return "unknown error"
    text = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "[redacted]", text)
    text = re.sub(
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
        "[redacted]",
        text,
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_length]


def _rpc_result(responses: Mapping[Any, Any], request_id: int, label: str) -> dict[str, Any]:
    response = responses.get(request_id)
    if not isinstance(response, Mapping):
        raise AppServerProtocolError(f"Codex app-server returned no {label} response")
    error = response.get("error")
    if error is not None:
        if isinstance(error, Mapping):
            code = error.get("code")
            message = _redact_error(error.get("message"))
            detail = f" ({code})" if code is not None else ""
            raise AppServerProtocolError(f"{label} failed{detail}: {message}")
        raise AppServerProtocolError(f"{label} failed: {_redact_error(error)}")
    result = response.get("result")
    if not isinstance(result, Mapping):
        raise AppServerProtocolError(f"Codex app-server returned malformed {label} data")
    return dict(result)


def _window_from_rate_limit(value: Any) -> Optional[tuple[int, dict[str, Any]]]:
    if not isinstance(value, Mapping):
        return None
    duration = value.get("windowDurationMins")
    used = value.get("usedPercent")
    if isinstance(duration, bool) or isinstance(used, bool):
        return None
    try:
        duration_num = float(duration)
        used_num = float(used)
    except (TypeError, ValueError):
        return None
    if not duration_num.is_integer() or not math.isfinite(used_num):
        return None
    if used_num < 0 or used_num > 100:
        return None

    resets_at = value.get("resetsAt")
    if isinstance(resets_at, bool):
        resets_at = None
    elif isinstance(resets_at, (int, float)) and math.isfinite(float(resets_at)):
        resets_at = int(resets_at)
    else:
        resets_at = None
    return int(duration_num), {
        "left_percent": 100.0 - used_num,
        "reset_at": resets_at,
    }


def map_rate_limit_windows(result: Any) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Map 5-hour/weekly windows by duration, never by primary/secondary order."""
    if not isinstance(result, Mapping):
        return None, None

    containers: list[Mapping[str, Any]] = []
    backward = result.get("rateLimits")
    if isinstance(backward, Mapping):
        containers.append(backward)

    by_id = result.get("rateLimitsByLimitId")
    if isinstance(by_id, Mapping):
        keys = sorted(by_id, key=lambda key: (str(key) != "codex", str(key)))
        for key in keys:
            item = by_id.get(key)
            if isinstance(item, Mapping) and item not in containers:
                containers.append(item)

    five_hour: Optional[dict[str, Any]] = None
    weekly: Optional[dict[str, Any]] = None
    for container in containers:
        for slot in ("primary", "secondary"):
            mapped = _window_from_rate_limit(container.get(slot))
            if not mapped:
                continue
            duration, window = mapped
            if duration == FIVE_HOUR_MINS and five_hour is None:
                five_hour = window
            elif duration == WEEKLY_MINS and weekly is None:
                weekly = window
    return five_hour, weekly


def parse_app_server_jsonl(stdout: str) -> LiveUsageResult:
    """Parse one initialize/account/rate-limit app-server JSONL exchange."""
    responses: dict[Any, Any] = {}
    for line_number, line in enumerate(stdout.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            raise AppServerProtocolError(
                f"Codex app-server emitted malformed JSON on line {line_number}"
            ) from exc
        if not isinstance(message, Mapping):
            raise AppServerProtocolError(
                f"Codex app-server emitted a non-object message on line {line_number}"
            )
        if "id" in message:
            responses[message.get("id")] = message

    _rpc_result(responses, 0, "initialize")
    account_result = _rpc_result(responses, 1, "account/read")
    rate_result = _rpc_result(responses, 2, "account/rateLimits/read")

    account = account_result.get("account")
    if not isinstance(account, Mapping):
        account = {}
    email = _clean_string(account.get("email"), max_length=320)
    plan = _clean_string(account.get("planType"), max_length=64)
    five_hour, weekly = map_rate_limit_windows(rate_result)
    if five_hour is None and weekly is None:
        raise AppServerProtocolError(
            "Codex app-server returned no 5-hour or weekly usage window"
        )
    return LiveUsageResult(
        provider="Codex app-server",
        email=email,
        plan=plan,
        five_hour=five_hour,
        weekly=weekly,
        stale=False,
    )


def _cli_search_dirs(home: Path, environ: Mapping[str, str], is_windows: bool) -> list[Path]:
    dirs = [home / ".local" / "bin", home / ".cargo" / "bin", home / ".volta" / "bin"]

    def add_env(name: str) -> None:
        value = environ.get(name)
        if value:
            dirs.append(Path(value))

    if is_windows:
        appdata = environ.get("APPDATA")
        localappdata = environ.get("LOCALAPPDATA")
        program_files = environ.get("ProgramFiles")
        program_files_x86 = environ.get("ProgramFiles(x86)")
        if appdata:
            dirs.extend([Path(appdata) / "npm", Path(appdata) / "nvm"])
        if localappdata:
            local = Path(localappdata)
            dirs.extend([
                local / "Programs" / "nodejs",
                local / "Programs" / "Microsoft VS Code" / "bin",
                local / "Volta" / "bin",
                local / "nvm",
            ])
        if program_files:
            dirs.append(Path(program_files) / "nodejs")
        if program_files_x86:
            dirs.append(Path(program_files_x86) / "nodejs")
        for name in ("NVM_HOME", "NVM_SYMLINK", "FNM_MULTISHELL_PATH", "VOLTA_HOME"):
            add_env(name)
        dirs.append(home / "scoop" / "shims")
    else:
        dirs.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])
        node_versions = home / ".nvm" / "versions" / "node"
        if node_versions.exists():
            dirs.extend(d / "bin" for d in node_versions.glob("v*") if d.is_dir())

    # nvm-windows stores launchers inside version directories below its root.
    expanded: list[Path] = []
    for directory in dirs:
        expanded.append(directory)
        try:
            expanded.extend(d for d in directory.glob("v*") if d.is_dir())
        except OSError:
            pass
    return expanded


def _is_windowsapps_path(path: Path) -> bool:
    return "\\windowsapps\\" in ("\\" + str(path).replace("/", "\\").lower().strip("\\") + "\\")


def _launcher_prefix(path: Path, is_windows: bool, environ: Mapping[str, str]) -> list[str]:
    if is_windows and path.suffix.lower() in {".cmd", ".bat"}:
        return [environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(path)]
    return [str(path)]


def _candidate_paths(
    *,
    home: Path,
    environ: Mapping[str, str],
    is_windows: bool,
) -> list[Path]:
    names = ("codex.exe", "codex.cmd", "codex.bat", "codex") if is_windows else ("codex",)
    candidates: list[Path] = []
    for name in names:
        found = shutil.which(name, path=environ.get("PATH"))
        if found:
            candidates.append(Path(found))
    for directory in _cli_search_dirs(home, environ, is_windows):
        for name in names:
            candidate = directory / name
            try:
                if candidate.is_file():
                    candidates.append(candidate)
            except OSError:
                continue

    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def find_codex_app_server(
    *,
    home: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
    is_windows: Optional[bool] = None,
) -> tuple[Optional[list[str]], str]:
    """Resolve a runnable official Codex CLI with app-server support.

    Successful resolution is cached.  Failed resolution is not, so installing
    the CLI while the switcher is open can be picked up by the next Refresh.
    """
    global _CODEX_APP_SERVER_CACHE
    if _CODEX_APP_SERVER_CACHE is not None:
        return list(_CODEX_APP_SERVER_CACHE), ""

    home = home or Path.home()
    environ = environ or os.environ
    is_windows = os.name == "nt" if is_windows is None else is_windows
    skipped_windowsapps = False
    errors: list[str] = []

    for candidate in _candidate_paths(home=home, environ=environ, is_windows=is_windows):
        if is_windows and _is_windowsapps_path(candidate):
            skipped_windowsapps = True
            continue
        prefix = _launcher_prefix(candidate, is_windows, environ)
        creationflags = _WINDOWS_HIDE if is_windows else 0
        try:
            version = subprocess.run(
                prefix + ["--version"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=creationflags,
            )
            version_text = (version.stdout or "") + (version.stderr or "")
            if version.returncode != 0 or "codex" not in version_text.lower():
                errors.append(f"{candidate.name} failed its version check")
                continue
            help_result = subprocess.run(
                prefix + ["app-server", "--help"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=creationflags,
            )
            if help_result.returncode != 0:
                errors.append(f"{candidate.name} has no runnable app-server")
                continue
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{candidate.name}: {_redact_error(exc, max_length=120)}")
            continue
        _CODEX_APP_SERVER_CACHE = list(prefix)
        return list(prefix), ""

    if skipped_windowsapps:
        boundary = "the WindowsApps Codex shim is inaccessible and was skipped"
    else:
        boundary = "no Codex CLI launcher was found"
    if errors:
        boundary += f"; {_redact_error(errors[-1], max_length=160)}"
    return None, f"Codex app-server unavailable: {boundary}"


def run_codex_app_server(
    command: Sequence[str],
    *,
    timeout: int = 25,
    env: Optional[Mapping[str, str]] = None,
) -> LiveUsageResult:
    """Run one bounded, sequential stdio JSONL account/rate-limit exchange.

    Each request is flushed and acknowledged before the next request is sent.
    This matters on Windows, where writing the whole exchange through a ``.cmd``
    launcher at once can reach app-server as one chunk and be rejected as JSON
    with trailing characters.
    """
    messages = [
        {
            "method": "initialize",
            "id": 0,
            "params": {
                "clientInfo": {
                    "name": "kalikot_profile_switcher",
                    "title": "Kalikot Profile Switcher",
                    "version": "2.0",
                }
            },
        },
        {"method": "initialized", "params": {}},
        {"method": "account/read", "id": 1, "params": {"refreshToken": False}},
        {"method": "account/rateLimits/read", "id": 2},
    ]
    process: Optional[subprocess.Popen[str]] = None
    stdout_queue: queue.Queue[Optional[str]] = queue.Queue()
    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    pending_response_ids: set[Any] = set()

    def pump_stdout(stream: Any) -> None:
        try:
            for line in stream:
                stdout_queue.put(line)
        finally:
            stdout_queue.put(None)

    def pump_stderr(stream: Any) -> None:
        for line in stream:
            stderr_lines.append(line)

    deadline = time.monotonic() + timeout

    def send(message: Mapping[str, Any]) -> None:
        if process is None or process.stdin is None:
            raise AppServerProtocolError("Codex app-server stdin is unavailable")
        process.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        process.stdin.flush()

    def receive(request_id: int, label: str) -> None:
        if request_id in pending_response_ids:
            return
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AppServerProtocolError(
                    f"Codex app-server timed out after {timeout}s waiting for {label}"
                )
            try:
                line = stdout_queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise AppServerProtocolError(
                    f"Codex app-server timed out after {timeout}s waiting for {label}"
                ) from exc
            if line is None:
                detail = _redact_error("".join(stderr_lines))
                raise AppServerProtocolError(
                    f"Codex app-server exited before {label}: {detail}"
                )
            stdout_lines.append(line)
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                raise AppServerProtocolError(
                    f"Codex app-server emitted malformed JSON while waiting for {label}"
                ) from exc
            if isinstance(message, Mapping) and "id" in message:
                response_id = message.get("id")
                if response_id == request_id:
                    return
                pending_response_ids.add(response_id)

    try:
        process = subprocess.Popen(
            list(command) + ["app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
            creationflags=_WINDOWS_HIDE if os.name == "nt" else 0,
        )
        if process.stdout is None or process.stderr is None:
            raise AppServerProtocolError("Codex app-server pipes are unavailable")
        threading.Thread(
            target=pump_stdout, args=(process.stdout,), daemon=True
        ).start()
        threading.Thread(
            target=pump_stderr, args=(process.stderr,), daemon=True
        ).start()

        send(messages[0])
        receive(0, "initialize")
        send(messages[1])
        send(messages[2])
        receive(1, "account/read")
        send(messages[3])
        receive(2, "account/rateLimits/read")

        if process.stdin is not None:
            process.stdin.close()
        remaining = max(0.1, deadline - time.monotonic())
        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired as exc:
            raise AppServerProtocolError(
                f"Codex app-server timed out after {timeout}s while exiting"
            ) from exc
        if returncode != 0:
            detail = _redact_error("".join(stderr_lines) or "".join(stdout_lines))
            raise AppServerProtocolError(
                f"Codex app-server exited with code {returncode}: {detail}"
            )
        return parse_app_server_jsonl("".join(stdout_lines))
    except OSError as exc:
        raise AppServerProtocolError(
            f"Codex app-server could not start: {_redact_error(exc)}"
        ) from exc
    finally:
        if process is not None and process.poll() is None:
            try:
                if process.stdin is not None and not process.stdin.closed:
                    process.stdin.close()
            except OSError:
                pass
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)


def fetch_official_live_usage() -> LiveUsageResult:
    command, error = find_codex_app_server()
    if command is None:
        return LiveUsageResult(provider="Codex app-server", error=error)
    try:
        return run_codex_app_server(command)
    except AppServerProtocolError as exc:
        return LiveUsageResult(
            provider="Codex app-server",
            error=_redact_error(exc),
            stale=is_dead_token_error(exc) or None,
        )


def is_dead_token_error(value: Any) -> bool:
    blob = str(value).lower()
    markers = (
        "app_session_terminated",
        "session has ended",
        "session_terminated",
        "token_invalidated",
        "already been used",
    )
    return any(marker in blob for marker in markers)


def parse_codex_profiles_status(status: Any) -> LiveUsageResult:
    """Parse the optional codex-profiles compatibility provider response."""
    raw_profile: Any = None
    if isinstance(status, Mapping):
        profiles = status.get("profiles")
        if isinstance(profiles, list) and profiles:
            raw_profile = profiles[0]
        elif "id" in status or "usage" in status or "error" in status:
            raw_profile = status
    if not isinstance(raw_profile, Mapping):
        return LiveUsageResult(
            provider="codex-profiles",
            error="codex-profiles returned no profile data",
        )

    error = raw_profile.get("error")
    if error:
        return LiveUsageResult(
            provider="codex-profiles",
            error=f"codex-profiles failed: {_redact_error(error)}",
            stale=is_dead_token_error(error) or None,
        )

    five_hour: Optional[dict[str, Any]] = None
    weekly: Optional[dict[str, Any]] = None

    def legacy_window(value: Any) -> Optional[dict[str, Any]]:
        if not isinstance(value, Mapping):
            return None
        left = value.get("left_percent")
        if isinstance(left, bool):
            return None
        try:
            left_num = float(left)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(left_num) or left_num < 0 or left_num > 100:
            return None
        reset_at = value.get("reset_at")
        if isinstance(reset_at, bool):
            reset_at = None
        elif isinstance(reset_at, (int, float)) and math.isfinite(float(reset_at)):
            reset_at = int(reset_at)
        else:
            reset_at = None
        return {"left_percent": left_num, "reset_at": reset_at}

    usage = raw_profile.get("usage")
    if isinstance(usage, Mapping):
        buckets = usage.get("buckets")
        if isinstance(buckets, list):
            for bucket in buckets:
                if not isinstance(bucket, Mapping):
                    continue
                if five_hour is None:
                    five_hour = legacy_window(bucket.get("five_hour"))
                if weekly is None:
                    weekly = legacy_window(bucket.get("weekly"))

    result = LiveUsageResult(
        provider="codex-profiles",
        email=_clean_string(raw_profile.get("email"), max_length=320),
        plan=_clean_string(raw_profile.get("plan"), max_length=64),
        five_hour=five_hour,
        weekly=weekly,
        stale=False,
    )
    if not result.has_usable_usage:
        result.error = "codex-profiles returned no usable usage window"
    return result


def choose_live_usage(attempts: Sequence[LiveUsageResult]) -> LiveUsageResult:
    """Prefer the first provider with usable usage; otherwise combine errors."""
    for attempt in attempts:
        if attempt.has_usable_usage:
            return attempt
    errors = [attempt.error for attempt in attempts if attempt.error]
    email = next((attempt.email for attempt in attempts if attempt.email), "")
    plan = next((attempt.plan for attempt in attempts if attempt.plan), "")
    stale = True if any(attempt.stale is True for attempt in attempts) else None
    return LiveUsageResult(
        email=email,
        plan=plan,
        error="; ".join(dict.fromkeys(errors)) or "no live usage provider returned usable data",
        stale=stale,
    )


def choose_refresh_target(
    selected_name: Optional[str],
    profile_names: Iterable[str],
    active_name: Optional[str],
) -> Optional[str]:
    """Keep a valid selection, otherwise default Refresh to the active account."""
    names = set(profile_names)
    if selected_name in names:
        return selected_name
    if active_name in names:
        return active_name
    return None


def refresh_status_message(
    *,
    profile_count: int,
    target_name: Optional[str],
    target_is_active: bool,
    live_result: Optional[LiveUsageResult],
    cached_at: Optional[float],
    metadata_persisted: bool,
    relative_time: Optional[str] = None,
) -> str:
    """Build an honest status line from metadata and live-provider outcomes."""
    metadata = f"Refreshed local email/plan metadata for {profile_count} profile(s)"
    if not metadata_persisted:
        metadata += " (metadata cache could not be saved)"
    if not target_name:
        return metadata + "."
    if not target_is_active:
        if cached_at is not None:
            age = relative_time or "an earlier refresh"
            return (
                metadata + f". '{target_name}' is not active - showing CACHED usage "
                f"from {age}; switch to it for live usage."
            )
        return (
            metadata + f". '{target_name}' is not active - no cached usage; "
            "switch to it for live usage."
        )
    if live_result and live_result.has_usable_usage:
        provider = live_result.provider or "live provider"
        return (
            f"Refreshed '{target_name}' live usage via {provider}; "
            f"local metadata refreshed for {profile_count} profile(s)."
        )
    detail = (live_result.error if live_result and live_result.error else
              "no live usage provider returned usable data")
    return metadata + f". Live usage unavailable for '{target_name}': {detail}."
