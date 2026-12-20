"""
Export one Chrome profile's cookies (macOS).

Reads a private copy of the profile's cookie database and decrypts it with the
"Chrome Safe Storage" Keychain password. macOS asks the user to approve that
Keychain read. The profile itself is never modified.
"""

import ctypes
import hashlib
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

WINDOWS_TO_UNIX_SECONDS = 11644473600
SAMESITE = {0: "no_restriction", 1: "lax", 2: "strict"}


class CookieExportError(Exception):
    pass


def read_keychain_password() -> str:
    try:
        res = subprocess.run(
            ["security", "find-generic-password", "-w", "-s", "Chrome Safe Storage", "-a", "Chrome"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        raise CookieExportError("Timed out waiting for the Keychain prompt")
    if res.returncode != 0:
        raise CookieExportError("Keychain access was denied, so the cookies can't be decrypted")
    return res.stdout.rstrip("\n")


def derive_key(password: str) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", password.encode("utf-8"), b"saltysalt", 1003, 16)


def _aes_cbc_decrypt(key: bytes, data: bytes) -> bytes:
    """AES-128-CBC with PKCS7 padding, using macOS CommonCrypto."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.CCCrypt.argtypes = [
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
        ctypes.c_char_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    out = ctypes.create_string_buffer(len(data) + 16)
    moved = ctypes.c_size_t(0)
    # operation=decrypt(1), algorithm=AES(0), options=PKCS7(1)
    status = lib.CCCrypt(1, 0, 1, key, len(key), b" " * 16, data, len(data), out, len(out), ctypes.byref(moved))
    if status != 0:
        raise ValueError(f"CCCrypt failed: {status}")
    return out.raw[: moved.value]


def decrypt_value(encrypted: bytes, host: str, key: bytes) -> str:
    if not encrypted.startswith(b"v10"):
        raise ValueError("Unknown cookie encryption version")
    plain = _aes_cbc_decrypt(key, encrypted[3:])
    # Newer Chrome prefixes the value with SHA-256(host_key).
    digest = hashlib.sha256(host.encode("utf-8")).digest()
    if plain.startswith(digest):
        plain = plain[len(digest):]
    return plain.decode("utf-8")


def find_cookie_db(profile_dir: Path) -> Path | None:
    for candidate in (profile_dir / "Network" / "Cookies", profile_dir / "Cookies"):
        if candidate.is_file():
            return candidate
    return None


def _read_rows(db_path: Path) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "Cookies"
        shutil.copyfile(db_path, copy)
        for suffix in ("-journal", "-wal"):
            side = db_path.with_name(db_path.name + suffix)
            if side.is_file():
                shutil.copyfile(side, copy.with_name(copy.name + suffix))
        conn = sqlite3.connect(copy)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM cookies")]
        finally:
            conn.close()


def _to_cookie(row: dict, value: str) -> dict | None:
    cookie = {
        "domain": row["host_key"],
        "name": row["name"],
        "value": value,
        "path": row["path"],
        "secure": bool(row["is_secure"]),
        "httpOnly": bool(row["is_httponly"]),
    }
    if row.get("samesite") in SAMESITE:
        cookie["sameSite"] = SAMESITE[row["samesite"]]
    if row.get("has_expires") and row.get("expires_utc"):
        expires = row["expires_utc"] / 1_000_000 - WINDOWS_TO_UNIX_SECONDS
        if expires <= time.time():
            return None
        cookie["expirationDate"] = expires
    if row.get("top_frame_site_key"):
        cookie["partitionKey"] = {
            "topLevelSite": row["top_frame_site_key"],
            "hasCrossSiteAncestor": bool(row.get("has_cross_site_ancestor")),
        }
    return cookie


def export_cookies(profile_dir: Path, get_password=read_keychain_password) -> dict:
    db_path = find_cookie_db(profile_dir)
    if not db_path:
        raise CookieExportError("This profile has no cookies yet")
    try:
        rows = _read_rows(db_path)
    except (OSError, sqlite3.Error) as exc:
        raise CookieExportError(f"Could not read the cookie database: {exc}")

    key = derive_key(get_password())
    cookies: list[dict] = []
    failed = 0
    for row in rows:
        try:
            encrypted = bytes(row.get("encrypted_value") or b"")
            value = decrypt_value(encrypted, row["host_key"], key) if encrypted else row["value"]
        except ValueError:
            failed += 1
            continue
        cookie = _to_cookie(row, value)
        if cookie:
            cookies.append(cookie)

    if not cookies:
        raise CookieExportError("No cookies could be decrypted" if failed else "This profile has no unexpired cookies")
    return {
        "format": "chrome-profile-cookies",
        "version": 1,
        "exportedAt": datetime.now(timezone.utc).isoformat(),
        "failed": failed,
        "cookies": cookies,
    }
