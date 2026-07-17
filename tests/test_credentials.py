from __future__ import annotations

from freeapi.credentials import (
    CredentialVault,
    DevinCredentials,
    generate_totp,
    mask_username,
    normalize_totp_secret,
)
from freeapi.store import Store


class ReversingProtector:
    available = True

    def protect(self, value: bytes) -> bytes:
        return value[::-1]

    def unprotect(self, value: bytes) -> bytes:
        return value[::-1]


def test_totp_matches_rfc_vector_and_accepts_uri() -> None:
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert generate_totp(secret, timestamp=59) == "287082"
    uri = f"otpauth://totp/GitHub:test?secret={secret}&issuer=GitHub"
    assert normalize_totp_secret(uri) == secret


def test_username_masking() -> None:
    assert mask_username("octocat") == "oc***t"
    assert mask_username("a@example.com") == "a***@example.com"


def test_vault_round_trip_never_stores_plaintext(tmp_path) -> None:
    db_path = tmp_path / "freeapi.db"
    store = Store(db_path)
    vault = CredentialVault(store, ReversingProtector())
    otp_url = "https://kloping.top/api/2fa0?secret=JBSWY3DPEHPK3PXP"
    value = DevinCredentials(
        "octocat", "correct horse battery staple", "", otp_url
    )
    vault.save("main", value)

    metadata = vault.metadata("main")
    assert metadata["saved"] is True
    assert metadata["username_hint"] == "oc***t"
    assert vault.load("main") == value

    store.close()
    raw = db_path.read_bytes()
    assert b"correct horse battery staple" not in raw
    assert b"octocat" not in raw
    assert b"kloping.top" not in raw
    assert b"JBSWY3DPEHPK3PXP" not in raw


def test_vault_delete(tmp_path) -> None:
    store = Store(tmp_path / "freeapi.db")
    vault = CredentialVault(store, ReversingProtector())
    vault.save("main", DevinCredentials("octocat", "password"))
    assert vault.delete("main") is True
    assert vault.delete("main") is False
    assert vault.load("main") is None
    store.close()
