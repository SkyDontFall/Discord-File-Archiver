"""In-memory data key that binds stored secrets to the Disbott app password (audit H2).

How it fits together:

- ``auth.json`` holds a random 32-byte *data key* (DEK), DPAPI-encrypted with a *key-encryption
  key* (KEK) as extra entropy. The KEK is derived from the app password with Argon2id
  (``AppAuthManager.open_vault``). Without the password the DEK cannot be recovered, even by the
  same Windows user.
- While the app is unlocked the DEK lives here. ``dpapi.protect_secret`` uses it as DPAPI entropy,
  so the bot token (``config.json``) and the tracker state (``tracker_state.json``) need both the
  Windows user *and* the app password to decrypt.
- Locking the app calls ``lock()``. Objects that are already running (the tracker bot's store)
  keep their own copy until they stop, so a save during shutdown never downgrades the file.

This protects against someone using an unlocked Windows session (or a copied profile) without
the app password. It does not protect against malware running as the same user while the app is
unlocked: that malware can read process memory.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_key: bytes | None = None


def unlock(key: bytes) -> None:
    """Hold the data key in memory (called after the app password is verified)."""
    global _key
    if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
        raise ValueError("vault key must be 32 bytes")
    with _lock:
        _key = bytes(key)


def lock() -> None:
    """Forget the data key."""
    global _key
    with _lock:
        _key = None


def current_key() -> bytes | None:
    """The data key while unlocked, else None."""
    with _lock:
        return _key


def is_unlocked() -> bool:
    return current_key() is not None
