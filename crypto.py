"""
Symmetric encryption for credentials stored in the database (Fernet: AES-128-CBC + HMAC).

The key lives in `secret.key` next to this file, generated on first run with 0600
permissions. SECURITY: this key decrypts every stored credential. Keep the file
private, back it up, and never commit it. Losing it makes stored servers unusable.
"""

from __future__ import annotations

import os

from cryptography.fernet import Fernet, InvalidToken

from config import KEY_PATH

__all__ = ["encrypt", "decrypt", "InvalidToken"]


def _load_key() -> bytes:
    if KEY_PATH.exists():
        return KEY_PATH.read_bytes().strip()
    key = Fernet.generate_key()
    # Create with 0600 from the start instead of chmod-after-write.
    fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


_fernet = Fernet(_load_key())


def encrypt(plaintext: str) -> str:
    return _fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    return _fernet.decrypt(token.encode("ascii")).decode("utf-8")


if __name__ == "__main__":
    sample = "p@ss — رمز"
    assert decrypt(encrypt(sample)) == sample
    print("crypto.py OK")
