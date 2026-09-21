"""Small Windows Credential Manager adapter compatible with aisw/keyring-rs.

Only opaque strings cross this boundary.  Callers must never log or display them.
keyring-rs 3.x maps ``Entry::new(service, account)`` to the Windows generic
credential target ``<account>.<service>``; matching that convention keeps the
Python fallback interoperable with upstream aisw.
"""
from __future__ import annotations

import os
from typing import Optional, Protocol


class CredentialStoreError(RuntimeError):
    """Credential Manager operation failed without exposing secret material."""


class CredentialStore(Protocol):
    def read(self, service: str, account: str) -> Optional[str]: ...
    def write(self, service: str, account: str, secret: str) -> None: ...
    def delete(self, service: str, account: str) -> None: ...


def target_name(service: str, account: str) -> str:
    if not service or not account or "\x00" in service or "\x00" in account:
        raise ValueError("credential service and account must be non-empty")
    return f"{account}.{service}"


def _target_candidates(service: str, account: str) -> tuple[str, ...]:
    # Antigravity CLI 1.2.x uses the Go-keyring WinCred target below, while
    # aisw/keyring-rs uses ``account.service``. Read both during the transition.
    if service == "gemini" and account == "antigravity":
        return ("gemini:antigravity", target_name(service, account))
    return (target_name(service, account),)


def _target_encoding(target: str) -> str:
    if target == "gemini:antigravity" or target.startswith(("profile:agy:", "backup:agy:")):
        # Current agy OAuth payloads exceed WinCred's 2560-byte ceiling when
        # doubled as UTF-16. UTF-8 keeps the opaque JSON in Credential Manager.
        return "utf-8"
    return "utf-16-le"


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_ENTERPRISE = 3
    ERROR_NOT_FOUND = 1168

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD)]

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    PCREDENTIALW = ctypes.POINTER(CREDENTIALW)
    _advapi = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    _advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                  wintypes.DWORD, ctypes.POINTER(PCREDENTIALW)]
    _advapi.CredReadW.restype = wintypes.BOOL
    _advapi.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
    _advapi.CredWriteW.restype = wintypes.BOOL
    _advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                    wintypes.DWORD]
    _advapi.CredDeleteW.restype = wintypes.BOOL
    _advapi.CredFree.argtypes = [ctypes.c_void_p]
    _advapi.CredFree.restype = None


class WindowsCredentialStore:
    """Read/write Windows generic credentials using keyring-rs target names."""

    def _require_windows(self) -> None:
        if os.name != "nt":
            raise CredentialStoreError("Windows Credential Manager is unavailable")

    def read(self, service: str, account: str) -> Optional[str]:
        self._require_windows()
        for target in _target_candidates(service, account):
            pointer = PCREDENTIALW()
            if not _advapi.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
                error = ctypes.get_last_error()
                if error == ERROR_NOT_FOUND:
                    continue
                raise CredentialStoreError(f"credential read failed (Windows error {error})")
            try:
                credential = pointer.contents
                if not credential.CredentialBlob or not credential.CredentialBlobSize:
                    return ""
                raw = ctypes.string_at(credential.CredentialBlob,
                                       credential.CredentialBlobSize)
                try:
                    return raw.decode(_target_encoding(target))
                except UnicodeDecodeError as exc:
                    raise CredentialStoreError("credential contains invalid encoding") from exc
            finally:
                _advapi.CredFree(pointer)
        return None

    def write(self, service: str, account: str, secret: str) -> None:
        self._require_windows()
        target = _target_candidates(service, account)[0]
        raw = secret.encode(_target_encoding(target))
        if len(raw) > 5 * 512:
            raise CredentialStoreError("credential is too large for Windows Credential Manager")
        blob = (ctypes.c_ubyte * max(1, len(raw)))()
        if raw:
            ctypes.memmove(blob, raw, len(raw))
        credential = CREDENTIALW()
        credential.Type = CRED_TYPE_GENERIC
        credential.TargetName = target
        credential.Comment = "Managed by KalikotAISW / aisw"
        credential.CredentialBlobSize = len(raw)
        credential.CredentialBlob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_ubyte))
        credential.Persist = CRED_PERSIST_ENTERPRISE
        credential.UserName = account
        if not _advapi.CredWriteW(ctypes.byref(credential), 0):
            error = ctypes.get_last_error()
            raise CredentialStoreError(f"credential write failed (Windows error {error})")

    def delete(self, service: str, account: str) -> None:
        self._require_windows()
        for target in _target_candidates(service, account):
            if _advapi.CredDeleteW(target, CRED_TYPE_GENERIC, 0):
                continue
            error = ctypes.get_last_error()
            if error != ERROR_NOT_FOUND:
                raise CredentialStoreError(f"credential delete failed (Windows error {error})")


class MemoryCredentialStore:
    """Test-only compatible store.  Values remain process-local."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def read(self, service: str, account: str) -> Optional[str]:
        return self.values.get((service, account))

    def write(self, service: str, account: str, secret: str) -> None:
        self.values[(service, account)] = secret

    def delete(self, service: str, account: str) -> None:
        self.values.pop((service, account), None)
