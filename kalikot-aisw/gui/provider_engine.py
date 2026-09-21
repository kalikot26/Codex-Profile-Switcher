"""Provider-neutral AISW runtime adapter and safe Python fallback.

The fallback intentionally implements only the surface KalikotAISW consumes.
It preserves the upstream v2 registry and profile layout so a runnable upstream
``aisw`` can take over later without migration.
"""
from __future__ import annotations

import contextlib
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

from windows_credentials import CredentialStore, WindowsCredentialStore


AISW_HOME = Path.home() / ".aisw"
USER_HOME = Path.home()
SUPPORTED_SCHEMA = 2
FALLBACK_VERSION = "0.3.10-kalikot.1"
PROVIDERS = ("codex", "claude", "antigravity")
_VALID_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

LIVE_AGY_SERVICE = "gemini"
LIVE_AGY_ACCOUNT = "antigravity"
MANAGED_SERVICE = "aisw"

GITHUB_LATEST = "https://api.github.com/repos/burakdede/aisw/releases/latest"
WINDOWS_ASSET = "aisw-x86_64-pc-windows-msvc.exe"


class ProviderError(RuntimeError):
    def __init__(self, kind: str, message: str, remediation: Optional[str] = None):
        super().__init__(message)
        self.kind = kind
        self.remediation = remediation

    def envelope(self) -> dict[str, Any]:
        error: dict[str, Any] = {"kind": self.kind, "message": str(self)}
        if self.remediation:
            error["remediation"] = {
                "kind": "run_command", "command": self.remediation, "safe": True
            }
        return {"ok": False, "error": error}


@dataclass(frozen=True)
class ProfileRecord:
    provider: str
    name: str
    label: Optional[str]
    auth_method: str
    credential_backend: str
    active: bool
    credentials_present: bool
    session_count: int = 0


@dataclass(frozen=True)
class RuntimeProbe:
    mode: str
    version: str
    command: tuple[str, ...]
    capabilities: dict[str, Any]
    error: Optional[str] = None


@dataclass
class AntigravitySnapshot:
    secret: Optional[str]
    app_files: dict[str, bytes]
    shared_files: dict[str, bytes]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")


def _profile_dir(provider: str, name: str) -> Path:
    _validate_provider(provider)
    _validate_name(name)
    return AISW_HOME / "profiles" / provider / name


def _validate_provider(provider: str) -> None:
    if provider not in PROVIDERS:
        raise ProviderError("unsupported_provider", f"unsupported provider '{provider}'")


def _validate_name(name: str) -> None:
    if not _VALID_NAME.fullmatch(name):
        raise ProviderError(
            "invalid_profile_name",
            "profile name must use only A-Z, a-z, 0-9, '-' or '_' (max 64)",
        )


def _jwt_claims(value: str) -> Optional[Mapping[str, Any]]:
    if value.count(".") < 2:
        return None
    try:
        payload = value.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        return decoded if isinstance(decoded, Mapping) else None
    except (ValueError, UnicodeError, json.JSONDecodeError):
        return None


def _find_email(value: Any) -> Optional[str]:
    if isinstance(value, Mapping):
        for key in ("email", "emailAddress", "email_address", "mail", "primaryEmail"):
            candidate = value.get(key)
            if isinstance(candidate, str):
                candidate = candidate.strip().lower()
                if len(candidate) <= 320 and _EMAIL_RE.fullmatch(candidate):
                    return candidate
        for key in ("id_token", "idToken", "accessToken", "access_token"):
            token = value.get(key)
            if isinstance(token, str):
                claims = _jwt_claims(token)
                if claims:
                    email = _find_email(claims)
                    if email:
                        return email
        for nested in value.values():
            email = _find_email(nested)
            if email:
                return email
    elif isinstance(value, list):
        for nested in value:
            email = _find_email(nested)
            if email:
                return email
    return None


def _email_from_json_bytes(data: bytes) -> Optional[str]:
    try:
        return _find_email(json.loads(data.decode("utf-8")))
    except (UnicodeError, json.JSONDecodeError):
        return None


def _chmod_private(path: Path, directory: bool = False) -> None:
    try:
        path.chmod(0o700 if directory else 0o600)
    except OSError:
        pass


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_private(path.parent, directory=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _chmod_private(tmp)
        os.replace(tmp, path)
        _chmod_private(path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    _atomic_write(path, json.dumps(value, indent=2, ensure_ascii=False).encode("utf-8"))


@contextlib.contextmanager
def config_lock(timeout: float = 5.0) -> Iterator[None]:
    """Cross-process exclusive lock protecting config/profile mutations."""
    AISW_HOME.mkdir(parents=True, exist_ok=True)
    _chmod_private(AISW_HOME, directory=True)
    lock_path = AISW_HOME / "config.json.lock"
    handle = lock_path.open("a+b")
    if lock_path.stat().st_size == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while not acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                if time.monotonic() >= deadline:
                    raise ProviderError("lock_timeout", "AISW profile store is busy")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def load_config() -> dict[str, Any]:
    path = AISW_HOME / "config.json"
    if path.exists():
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ProviderError("invalid_config", "AISW config.json is unreadable or malformed") from exc
        if not isinstance(value, dict):
            raise ProviderError("invalid_config", "AISW config.json must contain an object")
    else:
        value = {"version": SUPPORTED_SCHEMA, "active": {}, "profiles": {}}
    version = value.get("version", SUPPORTED_SCHEMA)
    if not isinstance(version, int) or version < 1:
        raise ProviderError("invalid_config", "AISW config version is invalid")
    if version > SUPPORTED_SCHEMA:
        raise ProviderError(
            "unsupported_config_version",
            f"AISW config version {version} requires a newer runtime",
            "aisw version --json",
        )
    value.setdefault("version", SUPPORTED_SCHEMA)
    if not isinstance(value.get("active"), dict):
        raise ProviderError("invalid_config", "AISW active registry must be an object")
    if not isinstance(value.get("profiles"), dict):
        raise ProviderError("invalid_config", "AISW profiles registry must be an object")
    for provider in ("claude", "codex", "gemini", "antigravity"):
        value["active"].setdefault(provider, None)
        existing = value["profiles"].get(provider)
        if existing is None:
            value["profiles"][provider] = {}
        elif not isinstance(existing, dict):
            raise ProviderError("invalid_config", f"AISW profiles.{provider} must be an object")
    return value


def save_config(config: Mapping[str, Any]) -> None:
    _atomic_json(AISW_HOME / "config.json", config)


def _read_regular_tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    result: dict[str, bytes] = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ProviderError("unsafe_path", f"refusing symlink under {root}")
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            result[relative] = path.read_bytes()
    return result


def _write_tree_exact(root: Path, files: Mapping[str, bytes]) -> None:
    parent = root.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{root.name}.", suffix=".new", dir=parent))
    old = parent / f".{root.name}.{_stamp()}.old"
    try:
        for relative, data in files.items():
            candidate = Path(relative)
            if candidate.is_absolute() or ".." in candidate.parts:
                raise ProviderError("unsafe_path", "profile contains an unsafe relative path")
            _atomic_write(staging / candidate, data)
        if root.exists():
            os.replace(root, old)
        os.replace(staging, root)
        if old.exists():
            shutil.rmtree(old)
    except Exception:
        if root.exists() and old.exists():
            shutil.rmtree(root, ignore_errors=True)
        if old.exists():
            os.replace(old, root)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _credential_present(provider: str, name: str, meta: Mapping[str, Any],
                        store: Optional[CredentialStore]) -> bool:
    root = _profile_dir(provider, name)
    if provider == "codex":
        return (root / "auth.json").is_file()
    if provider == "claude":
        return (root / ".credentials.json").is_file() and (root / ".credentials.json").stat().st_size > 2
    backend = meta.get("credential_backend")
    if backend == "system_keyring" and store is not None:
        return store.read(MANAGED_SERVICE, f"profile:agy:{name}") is not None
    return (root / "keyring-secret.json").is_file()


class FallbackEngine:
    def __init__(self, store: Optional[CredentialStore] = None):
        self.store = store or (WindowsCredentialStore() if os.name == "nt" else None)

    def version(self) -> dict[str, Any]:
        return {"ok": True, "version": FALLBACK_VERSION, "runtime": "kalikot-python-fallback"}

    def capabilities(self) -> dict[str, Any]:
        return {
            "ok": True,
            "schema_version": SUPPORTED_SCHEMA,
            "tools": {
                "codex": {"profiles": True, "isolated_sessions": True},
                "claude": {"profiles": True, "isolated_sessions": True},
                "antigravity": {"profiles": True, "isolated_sessions": False,
                                 "shared_live_keyring": os.name == "nt"},
            },
            "commands": ["version", "capabilities", "list", "status", "add",
                         "use", "rename", "remove", "doctor", "verify"],
        }

    def profile_email(self, provider: str, name: str) -> Optional[str]:
        _validate_provider(provider)
        _validate_name(name)
        if provider == "antigravity":
            secret = self._managed_secret(name)
            if not secret:
                return None
            try:
                return _find_email(json.loads(secret))
            except json.JSONDecodeError:
                return None
        if provider == "claude":
            root = _profile_dir(provider, name)
            for filename in ("oauth-account.json", ".claude.json", ".credentials.json"):
                path = root / filename
                try:
                    if path.is_file():
                        email = _email_from_json_bytes(path.read_bytes())
                        if email:
                            return email
                except OSError:
                    continue
        return None

    def list_profiles(self, provider: str) -> list[ProfileRecord]:
        _validate_provider(provider)
        config = load_config()
        active = config["active"].get(provider)
        records: list[ProfileRecord] = []
        registered = config["profiles"].get(provider, {})
        names = set(registered)
        root = AISW_HOME / "profiles" / provider
        if root.is_dir():
            names.update(path.name for path in root.iterdir()
                         if path.is_dir() and _VALID_NAME.fullmatch(path.name))
        for name in sorted(names, key=str.casefold):
            meta = registered.get(name)
            meta = meta if isinstance(meta, Mapping) else {}
            stored_label = meta.get("label") if isinstance(meta.get("label"), str) else None
            records.append(ProfileRecord(
                provider=provider,
                name=name,
                label=stored_label or self.profile_email(provider, name),
                auth_method=str(meta.get("auth_method") or "o_auth"),
                credential_backend=str(meta.get("credential_backend") or "file"),
                active=name == active,
                credentials_present=_credential_present(provider, name, meta, self.store),
            ))
        return records

    def register_claude(self, name: str, label: Optional[str] = None) -> ProfileRecord:
        _validate_name(name)
        credentials = _profile_dir("claude", name) / ".credentials.json"
        if not credentials.is_file() or credentials.stat().st_size <= 2:
            raise ProviderError("credentials_missing", "Claude login did not produce credentials")
        label = label or self.profile_email("claude", name)
        with config_lock():
            config = load_config()
            profiles = config["profiles"]["claude"]
            old = profiles.get(name) if isinstance(profiles.get(name), dict) else {}
            profiles[name] = {
                "added_at": old.get("added_at") or _now_iso(),
                "auth_method": "o_auth",
                "credential_backend": "file",
                "label": label if label is not None else old.get("label"),
            }
            save_config(config)
        return next(record for record in self.list_profiles("claude") if record.name == name)

    def mark_active(self, provider: str, name: str) -> None:
        _validate_provider(provider)
        with config_lock():
            config = load_config()
            if name not in config["profiles"][provider]:
                raise ProviderError("profile_not_found", f"profile '{name}' not found for {provider}")
            config["active"][provider] = name
            save_config(config)

    def _capture_antigravity(self) -> AntigravitySnapshot:
        if self.store is None:
            raise ProviderError("keyring_unavailable", "Windows Credential Manager is unavailable")
        return AntigravitySnapshot(
            secret=self.store.read(LIVE_AGY_SERVICE, LIVE_AGY_ACCOUNT),
            app_files=_read_regular_tree(USER_HOME / ".gemini" / "antigravity-cli"),
            shared_files=_read_regular_tree(USER_HOME / ".gemini" / "config"),
        )

    def _managed_secret(self, name: str) -> Optional[str]:
        if self.store is None:
            return None
        return self.store.read(MANAGED_SERVICE, f"profile:agy:{name}")

    def _write_antigravity_profile(self, name: str, label: Optional[str],
                                   snapshot: AntigravitySnapshot,
                                   *, overwrite: bool = False) -> None:
        if not snapshot.secret:
            raise ProviderError("credentials_missing", "no live Antigravity login found")
        if self.store is None:
            raise ProviderError("keyring_unavailable", "Windows Credential Manager is unavailable")
        config = load_config()
        if label is None:
            try:
                label = _find_email(json.loads(snapshot.secret))
            except json.JSONDecodeError:
                label = None
        incoming_identity = self._secret_identity(snapshot.secret)
        for existing_name in config["profiles"]["antigravity"]:
            if existing_name == name:
                continue
            existing_secret = self._managed_secret(existing_name)
            existing_identity = self._secret_identity(existing_secret)
            if snapshot.secret == existing_secret or (
                incoming_identity and existing_identity and incoming_identity == existing_identity
            ):
                raise ProviderError(
                    "duplicate_identity",
                    f"this Google account is already saved as profile '{existing_name}'",
                )
        root = _profile_dir("antigravity", name)
        old_secret = self._managed_secret(name)
        existed = root.exists()
        if existed and not overwrite:
            raise ProviderError("profile_exists", f"profile '{name}' already exists")
        root.mkdir(parents=True, exist_ok=True)
        try:
            self.store.write(MANAGED_SERVICE, f"profile:agy:{name}", snapshot.secret)
            _atomic_json(root / "keyring.json", {
                "service": LIVE_AGY_SERVICE, "account": LIVE_AGY_ACCOUNT
            })
            _write_tree_exact(root / "app", snapshot.app_files)
            _write_tree_exact(root / "shared", snapshot.shared_files)
            profiles = config["profiles"]["antigravity"]
            old = profiles.get(name) if isinstance(profiles.get(name), dict) else {}
            profiles[name] = {
                "added_at": old.get("added_at") or _now_iso(),
                "auth_method": "o_auth",
                "credential_backend": "system_keyring",
                "label": label if label is not None else old.get("label"),
            }
            save_config(config)
        except Exception:
            if old_secret is None:
                self.store.delete(MANAGED_SERVICE, f"profile:agy:{name}")
            else:
                self.store.write(MANAGED_SERVICE, f"profile:agy:{name}", old_secret)
            if not existed:
                shutil.rmtree(root, ignore_errors=True)
            raise

    def import_antigravity(self, name: str, label: Optional[str] = None,
                           *, overwrite: bool = False) -> ProfileRecord:
        _validate_name(name)
        with config_lock():
            self._write_antigravity_profile(
                name, label, self._capture_antigravity(), overwrite=overwrite
            )
        return next(record for record in self.list_profiles("antigravity") if record.name == name)

    @staticmethod
    def _secret_identity(secret: Optional[str]) -> Optional[str]:
        if not secret:
            return None
        try:
            value = json.loads(secret)
        except json.JSONDecodeError:
            return None
        candidates: list[str] = []
        if isinstance(value, Mapping):
            for key in ("email", "account", "account_id", "user", "subject", "sub"):
                item = value.get(key)
                if isinstance(item, str) and item:
                    candidates.append(f"{key}:{item.strip().lower()}")
            token = value.get("token")
            if isinstance(token, Mapping):
                for key in ("email", "account", "account_id", "sub"):
                    item = token.get(key)
                    if isinstance(item, str) and item:
                        candidates.append(f"{key}:{item.strip().lower()}")
            id_token = value.get("id_token")
            if isinstance(id_token, str) and id_token.count(".") >= 2:
                try:
                    payload = id_token.split(".")[1]
                    payload += "=" * (-len(payload) % 4)
                    claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
                    if isinstance(claims, Mapping):
                        for key in ("email", "sub", "hd"):
                            item = claims.get(key)
                            if isinstance(item, str) and item:
                                candidates.append(f"{key}:{item.strip().lower()}")
                except (ValueError, UnicodeError, json.JSONDecodeError):
                    pass
        if not candidates:
            return None
        return hashlib.sha256("|".join(sorted(candidates)).encode()).hexdigest()

    def clear_live_antigravity_login(self) -> None:
        if self.store is None:
            raise ProviderError("keyring_unavailable", "Windows Credential Manager is unavailable")
        self.store.delete(LIVE_AGY_SERVICE, LIVE_AGY_ACCOUNT)
        if self._capture_antigravity().secret is not None:
            raise ProviderError("verification_failed", "Antigravity live login could not be cleared")

    def sync_active_antigravity(self) -> bool:
        with config_lock():
            config = load_config()
            name = config["active"].get("antigravity")
            if not isinstance(name, str) or name not in config["profiles"]["antigravity"]:
                return False
            live = self._capture_antigravity()
            managed = self._managed_secret(name)
            live_id = self._secret_identity(live.secret)
            managed_id = self._secret_identity(managed)
            same = bool(live_id and managed_id and live_id == managed_id)
            if not same and live.secret != managed:
                return False
            meta = config["profiles"]["antigravity"][name]
            self._write_antigravity_profile(name, meta.get("label"), live, overwrite=True)
            return True

    def _profile_antigravity_snapshot(self, name: str) -> AntigravitySnapshot:
        root = _profile_dir("antigravity", name)
        secret = self._managed_secret(name)
        if not root.is_dir() or not secret:
            raise ProviderError("credentials_missing", f"profile '{name}' has no managed credentials")
        return AntigravitySnapshot(
            secret=secret,
            app_files=_read_regular_tree(root / "app"),
            shared_files=_read_regular_tree(root / "shared"),
        )

    def _restore_live_antigravity(self, snapshot: AntigravitySnapshot) -> None:
        if self.store is None:
            raise ProviderError("keyring_unavailable", "Windows Credential Manager is unavailable")
        _write_tree_exact(USER_HOME / ".gemini" / "antigravity-cli", snapshot.app_files)
        _write_tree_exact(USER_HOME / ".gemini" / "config", snapshot.shared_files)
        if snapshot.secret is None:
            self.store.delete(LIVE_AGY_SERVICE, LIVE_AGY_ACCOUNT)
        else:
            self.store.write(LIVE_AGY_SERVICE, LIVE_AGY_ACCOUNT, snapshot.secret)

    def switch_antigravity(self, name: str) -> None:
        _validate_name(name)
        with config_lock():
            config = load_config()
            if name not in config["profiles"]["antigravity"]:
                raise ProviderError("profile_not_found", f"profile '{name}' not found for antigravity")
            before = self._capture_antigravity()
            before_active = config["active"].get("antigravity")
            target = self._profile_antigravity_snapshot(name)
            backup_id = _stamp()
            backup_root = AISW_HOME / "backups" / backup_id / "antigravity-live"
            _write_tree_exact(backup_root / "app", before.app_files)
            _write_tree_exact(backup_root / "shared", before.shared_files)
            if self.store is not None and before.secret is not None:
                self.store.write(MANAGED_SERVICE, f"backup:agy:{backup_id}", before.secret)
            _atomic_json(backup_root / "receipt.json", {
                "backup_id": backup_id,
                "provider": "antigravity",
                "active_before": before_active,
                "secret_backend": "system_keyring" if before.secret is not None else "none",
            })
            try:
                self._restore_live_antigravity(target)
                applied = self._capture_antigravity()
                if applied.secret != target.secret or applied.app_files != target.app_files \
                        or applied.shared_files != target.shared_files:
                    raise ProviderError("verification_failed", "Antigravity profile apply verification failed")
                config["active"]["antigravity"] = name
                save_config(config)
            except Exception:
                self._restore_live_antigravity(before)
                config["active"]["antigravity"] = before_active
                save_config(config)
                raise

    def rename(self, provider: str, old: str, new: str) -> None:
        _validate_provider(provider)
        _validate_name(old)
        _validate_name(new)
        with config_lock():
            config = load_config()
            profiles = config["profiles"][provider]
            if old not in profiles:
                raise ProviderError("profile_not_found", f"profile '{old}' not found for {provider}")
            if new in profiles or _profile_dir(provider, new).exists():
                raise ProviderError("profile_exists", f"profile '{new}' already exists")
            src, dst = _profile_dir(provider, old), _profile_dir(provider, new)
            secret: Optional[str] = None
            if provider == "antigravity" and self.store is not None:
                secret = self._managed_secret(old)
                if secret is not None:
                    self.store.write(MANAGED_SERVICE, f"profile:agy:{new}", secret)
            try:
                os.replace(src, dst)
                profiles[new] = profiles.pop(old)
                if config["active"].get(provider) == old:
                    config["active"][provider] = new
                save_config(config)
                if provider == "antigravity" and self.store is not None:
                    self.store.delete(MANAGED_SERVICE, f"profile:agy:{old}")
            except Exception:
                if dst.exists() and not src.exists():
                    os.replace(dst, src)
                if provider == "antigravity" and self.store is not None:
                    self.store.delete(MANAGED_SERVICE, f"profile:agy:{new}")
                raise

    def remove(self, provider: str, name: str) -> Path:
        _validate_provider(provider)
        _validate_name(name)
        with config_lock():
            config = load_config()
            if name not in config["profiles"][provider]:
                raise ProviderError("profile_not_found", f"profile '{name}' not found for {provider}")
            src = _profile_dir(provider, name)
            backup_id = _stamp()
            backup = AISW_HOME / "backups" / backup_id / provider / name
            backup.parent.mkdir(parents=True, exist_ok=True)
            if src.exists():
                shutil.copytree(src, backup)
            secret = self._managed_secret(name) if provider == "antigravity" else None
            if secret is not None and self.store is not None:
                self.store.write(MANAGED_SERVICE, f"backup:agy:{backup_id}", secret)
                _atomic_json(backup.parent / "receipt.json", {
                    "backup_id": backup_id, "provider": provider, "profile": name,
                    "secret_backend": "system_keyring",
                })
            try:
                if src.exists():
                    shutil.rmtree(src)
                config["profiles"][provider].pop(name, None)
                if config["active"].get(provider) == name:
                    config["active"][provider] = None
                save_config(config)
                if provider == "antigravity" and self.store is not None:
                    self.store.delete(MANAGED_SERVICE, f"profile:agy:{name}")
            except Exception:
                if backup.exists() and not src.exists():
                    shutil.copytree(backup, src)
                if secret is not None and self.store is not None:
                    self.store.write(MANAGED_SERVICE, f"profile:agy:{name}", secret)
                    self.store.delete(MANAGED_SERVICE, f"backup:agy:{backup_id}")
                raise
            return backup

    def doctor(self) -> dict[str, Any]:
        checks = {
            "config": "ok",
            "claude_profiles": len(self.list_profiles("claude")),
            "codex_profiles": len(self.list_profiles("codex")),
            "antigravity_profiles": len(self.list_profiles("antigravity")),
            "windows_keyring": os.name == "nt" and self.store is not None,
        }
        return {"ok": True, "runtime": "kalikot-python-fallback", "checks": checks}

    def verify(self) -> dict[str, Any]:
        issues: list[dict[str, str]] = []
        for provider in PROVIDERS:
            for profile in self.list_profiles(provider):
                if not profile.credentials_present:
                    issues.append({"provider": provider, "profile": profile.name,
                                   "kind": "credentials_missing"})
        return {"ok": not issues, "summary": {"status": "pass" if not issues else "fail",
                                                "issues": issues}}


def _run_json(command: Sequence[str], timeout: int = 12) -> tuple[int, Any, str]:
    flags = 0x08000000 if os.name == "nt" else 0
    try:
        result = subprocess.run(list(command), capture_output=True, text=True,
                                timeout=timeout, creationflags=flags)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, None, f"{type(exc).__name__}: {exc}"
    raw = result.stdout.strip()
    try:
        value = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        value = None
    return result.returncode, value, (result.stderr or "").strip()


def probe_runtime(prefix: Sequence[str]) -> RuntimeProbe:
    command = tuple(prefix)
    rc1, version_data, err1 = _run_json([*command, "version", "--json"])
    rc2, capabilities, err2 = _run_json([*command, "capabilities", "--json"])
    if rc1 != 0 or rc2 != 0 or not isinstance(version_data, Mapping) \
            or not isinstance(capabilities, Mapping):
        return RuntimeProbe("fallback", FALLBACK_VERSION, command, {},
                            err2 or err1 or "AISW machine interface unavailable")
    if version_data.get("runtime") == "kalikot-python-fallback":
        return RuntimeProbe("fallback", str(version_data.get("version") or FALLBACK_VERSION),
                            command, dict(capabilities))
    tools = capabilities.get("tools")
    if not isinstance(tools, Mapping) or not all(
        name in tools or (name == "antigravity" and "agy" in tools)
        for name in PROVIDERS
    ):
        return RuntimeProbe("fallback", FALLBACK_VERSION, command, dict(capabilities),
                            "AISW capabilities do not cover required providers")
    version = version_data.get("version") or version_data.get("result", {}).get("version")
    return RuntimeProbe("external", str(version or "unknown"), command, dict(capabilities))


class ProviderEngine:
    """Facade preferring a valid upstream AISW machine API."""

    def __init__(self, prefix: Optional[Sequence[str]] = None,
                 fallback: Optional[FallbackEngine] = None):
        self.fallback = fallback or FallbackEngine()
        self.probe = probe_runtime(prefix) if prefix else RuntimeProbe(
            "fallback", FALLBACK_VERSION, (), {}, "AISW command not configured"
        )

    @property
    def mode(self) -> str:
        return self.probe.mode

    def _external(self, args: Sequence[str], timeout: int = 30) -> Any:
        rc, value, error = _run_json([*self.probe.command, *args, "--json"], timeout=timeout)
        if rc != 0:
            if isinstance(value, Mapping) and isinstance(value.get("error"), Mapping):
                detail = value["error"]
                raise ProviderError(str(detail.get("kind") or "aisw_failed"),
                                    str(detail.get("message") or "AISW command failed"))
            raise ProviderError("aisw_failed", error or "AISW command failed")
        return value

    def list_profiles(self, provider: str) -> list[ProfileRecord]:
        if self.mode != "external" or (os.name == "nt" and provider == "antigravity"):
            return self.fallback.list_profiles(provider)
        data = self._external(["list", provider])
        key = "agy" if provider == "antigravity" else provider
        group = data.get(key, {}) if isinstance(data, Mapping) else {}
        active = group.get("active") if isinstance(group, Mapping) else None
        rows = group.get("profiles", []) if isinstance(group, Mapping) else []
        if not isinstance(rows, list):
            raise ProviderError("invalid_response", "AISW list returned invalid profile data")
        result: list[ProfileRecord] = []
        for row in rows:
            if not isinstance(row, Mapping) or not isinstance(row.get("name"), str):
                raise ProviderError("invalid_response", "AISW list returned an invalid profile")
            result.append(ProfileRecord(
                provider=provider, name=row["name"],
                label=row.get("label") if isinstance(row.get("label"), str) else None,
                auth_method=str(row.get("auth") or row.get("auth_method") or "o_auth"),
                credential_backend=str(row.get("credential_backend") or "file"),
                active=row["name"] == active,
                credentials_present=bool(row.get("credentials_present", True)),
            ))
        return result

    def rename(self, provider: str, old: str, new: str) -> None:
        if self.mode == "external" and not (os.name == "nt" and provider == "antigravity"):
            self._external(["rename", provider, old, new])
        else:
            self.fallback.rename(provider, old, new)

    def register_claude(self, name: str, label: Optional[str] = None) -> ProfileRecord:
        # The login already occurred inside this profile-owned CLAUDE_CONFIG_DIR.
        # Writing the shared v2 registry directly avoids importing unrelated live state.
        return self.fallback.register_claude(name, label)

    def import_antigravity(self, name: str, label: Optional[str] = None) -> None:
        if self.mode == "external" and os.name != "nt":
            args = ["add", "antigravity", name, "--from-live",
                    "--credential-backend", "system-keyring"]
            if label:
                args.extend(["--label", label])
            self._external(args, timeout=60)
        else:
            self.fallback.import_antigravity(name, label)

    def switch_antigravity(self, name: str) -> None:
        if self.mode == "external" and os.name != "nt":
            self._external(["use", "antigravity", name], timeout=60)
        else:
            self.fallback.switch_antigravity(name)

    def sync_active_antigravity(self) -> bool:
        # Upstream AISW performs same-identity outgoing sync during activation.
        if self.mode == "external" and os.name != "nt":
            return True
        return self.fallback.sync_active_antigravity()

    def remove(self, provider: str, name: str) -> None:
        if self.mode == "external" and not (os.name == "nt" and provider == "antigravity"):
            self._external(["remove", provider, name, "--yes"])
        else:
            self.fallback.remove(provider, name)

    def doctor(self) -> dict[str, Any]:
        if self.mode != "external":
            return self.fallback.doctor()
        _, value, error = _run_json([*self.probe.command, "doctor", "--json"], timeout=30)
        if isinstance(value, Mapping):
            return dict(value)
        raise ProviderError("aisw_failed", error or "AISW doctor returned invalid JSON")

    def verify(self) -> dict[str, Any]:
        if self.mode != "external":
            return self.fallback.verify()
        _, value, error = _run_json([*self.probe.command, "verify", "--json"], timeout=30)
        if isinstance(value, Mapping):
            return dict(value)
        raise ProviderError("aisw_failed", error or "AISW verify returned invalid JSON")


def parse_semver(value: str) -> tuple[int, int, int]:
    match = re.search(r"(?:^|v)(\d+)\.(\d+)\.(\d+)", value)
    if not match:
        raise ValueError(f"invalid semantic version: {value}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def latest_release(timeout: int = 10) -> dict[str, Any]:
    request = urllib.request.Request(GITHUB_LATEST, headers={"User-Agent": "KalikotAISW"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    if not isinstance(payload, dict) or not isinstance(payload.get("tag_name"), str):
        raise ProviderError("update_check_failed", "GitHub returned an invalid AISW release")
    assets = payload.get("assets")
    if not isinstance(assets, list):
        raise ProviderError("update_check_failed", "AISW release has no assets")
    by_name = {item.get("name"): item for item in assets if isinstance(item, dict)}
    if WINDOWS_ASSET not in by_name or f"{WINDOWS_ASSET}.sha256" not in by_name:
        raise ProviderError("update_check_failed", "AISW Windows release assets are incomplete")
    return {
        "tag": payload["tag_name"],
        "published_at": payload.get("published_at"),
        "asset_url": by_name[WINDOWS_ASSET]["browser_download_url"],
        "sha_url": by_name[f"{WINDOWS_ASSET}.sha256"]["browser_download_url"],
    }


def install_release(release: Mapping[str, Any], install_dir: Path,
                    *, timeout: int = 30) -> dict[str, Any]:
    """Download, verify, probe, and promote AISW; retain blocked binaries safely."""
    tag = str(release["tag"])
    install_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kalikot-aisw-update-") as raw_tmp:
        tmp = Path(raw_tmp)
        asset = tmp / WINDOWS_ASSET
        checksum_file = tmp / f"{WINDOWS_ASSET}.sha256"
        for url, path in ((str(release["asset_url"]), asset),
                          (str(release["sha_url"]), checksum_file)):
            request = urllib.request.Request(url, headers={"User-Agent": "KalikotAISW"})
            with urllib.request.urlopen(request, timeout=timeout) as response:
                _atomic_write(path, response.read())
        expected = checksum_file.read_text(encoding="utf-8").strip().split()[0].lower()
        actual = hashlib.sha256(asset.read_bytes()).hexdigest()
        if actual != expected:
            raise ProviderError("checksum_mismatch", "AISW download failed SHA-256 verification")
        staged = install_dir / f"aisw-{tag}.exe"
        shutil.copy2(asset, staged)
        probe = probe_runtime([str(staged)])
        verify_rc: Optional[int] = None
        verify_status: Optional[str] = None
        if probe.mode == "external":
            verify_rc, verify_data, _ = _run_json([str(staged), "verify", "--json"], timeout=20)
            if isinstance(verify_data, Mapping):
                summary = verify_data.get("summary")
                if isinstance(summary, Mapping):
                    verify_status = str(summary.get("status") or "unknown")
        receipt = {
            "attempted_at": _now_iso(), "tag": tag, "sha256": actual,
            "probe_mode": probe.mode, "probe_error": probe.error,
            "verify_exit": verify_rc, "verify_status": verify_status,
        }
        if probe.mode != "external":
            blocked = install_dir / f"aisw.exe.sac-blocked-{tag}.bak"
            os.replace(staged, blocked)
            receipt.update({"status": "PARTIAL", "retained": str(blocked)})
            _atomic_json(install_dir / f"update-receipt-{tag}.json", receipt)
            return receipt
        live = install_dir / "aisw.exe"
        previous = install_dir / f"aisw.exe.pre-{tag}.bak"
        if live.exists():
            os.replace(live, previous)
        try:
            os.replace(staged, live)
            promoted = probe_runtime([str(live)])
            if promoted.mode != "external":
                raise ProviderError("verification_failed", "promoted AISW failed capability probe")
        except Exception:
            if live.exists():
                live.unlink()
            if previous.exists():
                os.replace(previous, live)
            raise
        receipt.update({"status": "PASS", "installed": str(live),
                        "rollback": str(previous) if previous.exists() else None})
        _atomic_json(install_dir / f"update-receipt-{tag}.json", receipt)
        return receipt
