from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import struct
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

if TYPE_CHECKING:
    from .store import Store


class CredentialError(RuntimeError):
    """Raised when credentials cannot be protected, loaded or validated."""


class SecretProtector(Protocol):
    @property
    def available(self) -> bool: ...

    def protect(self, value: bytes) -> bytes: ...

    def unprotect(self, value: bytes) -> bytes: ...


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


class WindowsDPAPIProtector:
    """Protect secrets for the current Windows user with CryptProtectData."""

    _entropy = b"freeAPI:devin-credentials:v1"
    _ui_forbidden = 0x01

    @property
    def available(self) -> bool:
        return os.name == "nt"

    @staticmethod
    def _input_blob(value: bytes) -> tuple[_DataBlob, ctypes.Array[ctypes.c_char]]:
        buffer = ctypes.create_string_buffer(value)
        blob = _DataBlob(
            len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))
        )
        return blob, buffer

    def _crypt(self, value: bytes, *, decrypt: bool) -> bytes:
        if not self.available:
            raise CredentialError(
                "persistent credential storage requires Windows DPAPI; "
                "use one-time credentials on this platform"
            )
        source, source_buffer = self._input_blob(value)
        entropy, entropy_buffer = self._input_blob(self._entropy)
        output = _DataBlob()
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        if decrypt:
            ok = crypt32.CryptUnprotectData(
                ctypes.byref(source),
                None,
                ctypes.byref(entropy),
                None,
                None,
                self._ui_forbidden,
                ctypes.byref(output),
            )
        else:
            ok = crypt32.CryptProtectData(
                ctypes.byref(source),
                "freeAPI Devin credentials",
                ctypes.byref(entropy),
                None,
                None,
                self._ui_forbidden,
                ctypes.byref(output),
            )
        # Keep input buffers alive until the native call has returned.
        _ = source_buffer, entropy_buffer
        if not ok:
            raise CredentialError(f"Windows DPAPI failed with error {ctypes.get_last_error()}")
        try:
            return ctypes.string_at(output.pbData, output.cbData)
        finally:
            kernel32.LocalFree(output.pbData)

    def protect(self, value: bytes) -> bytes:
        return self._crypt(value, decrypt=False)

    def unprotect(self, value: bytes) -> bytes:
        return self._crypt(value, decrypt=True)


@dataclass(slots=True)
class DevinCredentials:
    username: str
    password: str
    totp_secret: str = ""
    otp_url: str = ""


def mask_username(username: str) -> str:
    value = username.strip()
    if not value:
        return ""
    if "@" in value:
        local, domain = value.split("@", 1)
        visible = local[:1] if local else ""
        return f"{visible}***@{domain}"
    if len(value) <= 2:
        return value[:1] + "***"
    return f"{value[:2]}***{value[-1:]}"


def normalize_totp_secret(value: str) -> str:
    secret = value.strip()
    if secret.lower().startswith("otpauth://"):
        secret = parse_qs(urlsplit(secret).query).get("secret", [""])[0]
    secret = "".join(secret.replace("-", "").split()).upper()
    if not secret:
        return ""
    try:
        padding = "=" * ((8 - len(secret) % 8) % 8)
        decoded = base64.b32decode(secret + padding, casefold=True)
    except Exception as error:  # noqa: BLE001
        raise CredentialError("TOTP setup key is not valid Base32") from error
    if len(decoded) < 10:
        raise CredentialError("TOTP setup key is too short")
    return secret


def generate_totp(secret: str, *, timestamp: float | None = None) -> str:
    normalized = normalize_totp_secret(secret)
    if not normalized:
        raise CredentialError("TOTP setup key is empty")
    padding = "=" * ((8 - len(normalized) % 8) % 8)
    key = base64.b32decode(normalized + padding, casefold=True)
    counter = int((time.time() if timestamp is None else timestamp) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code:06d}"


class CredentialVault:
    """Store only DPAPI-protected Devin credentials in SQLite."""

    def __init__(
        self, store: Store, protector: SecretProtector | None = None
    ) -> None:
        self.store = store
        self.protector = protector or WindowsDPAPIProtector()

    @property
    def persistent_supported(self) -> bool:
        return self.protector.available

    def save(self, account: str, credentials: DevinCredentials) -> None:
        if not credentials.username.strip() or not credentials.password:
            raise CredentialError("GitHub username and password are required")
        normalized_totp = normalize_totp_secret(credentials.totp_secret)
        payload = json.dumps(
            {
                "username": credentials.username.strip(),
                "password": credentials.password,
                "totp_secret": normalized_totp,
                "otp_url": credentials.otp_url.strip(),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        protected = self.protector.protect(payload)
        self.store.set_devin_credentials(
            account,
            mask_username(credentials.username),
            base64.b64encode(protected).decode("ascii"),
        )

    def load(self, account: str) -> DevinCredentials | None:
        row = self.store.get_devin_credentials(account)
        if row is None:
            return None
        try:
            protected = base64.b64decode(str(row["secret_blob"]), validate=True)
            payload = json.loads(self.protector.unprotect(protected).decode("utf-8"))
            return DevinCredentials(
                username=str(payload["username"]),
                password=str(payload["password"]),
                totp_secret=str(payload.get("totp_secret") or ""),
                otp_url=str(payload.get("otp_url") or ""),
            )
        except CredentialError:
            raise
        except Exception as error:  # noqa: BLE001
            raise CredentialError(
                "saved credentials could not be decrypted for the current Windows user"
            ) from error

    def metadata(self, account: str) -> dict[str, object]:
        row = self.store.get_devin_credentials(account)
        return {
            "saved": row is not None,
            "username_hint": str(row["username_hint"]) if row else "",
            "persistent_supported": self.persistent_supported,
            "updated_at": float(row["updated_at"]) if row else None,
        }

    def delete(self, account: str) -> bool:
        return self.store.delete_devin_credentials(account)
