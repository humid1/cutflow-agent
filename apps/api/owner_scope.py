"""Internal owner identifiers and collision-resistant idempotency namespaces."""
from __future__ import annotations

import hashlib
import re


def valid_owner(owner_id: object) -> bool:
    return isinstance(owner_id, str) and re.fullmatch(r'[0-9a-f]{32}', owner_id) is not None


def require_owner_or_legacy(owner_id: str | None) -> None:
    if owner_id is not None and not valid_owner(owner_id):
        raise ValueError('Invalid owner')


def key_hash(key: str | bytes) -> str:
    encoded = b'\x00cutflow-owned\x00' + key if isinstance(key, bytes) else key.encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def scoped_key(key: str | None, owner_id: str | None, domain: str) -> str | bytes | None:
    if key is None:
        return None
    if not isinstance(key, str) or not key.strip() or len(key) > 128 or '\x00' in key:
        raise ValueError('Invalid key')
    if owner_id is None:
        return key
    require_owner_or_legacy(owner_id)
    digest = hashlib.sha256((domain + '\x00' + owner_id + '\x00' + key).encode('utf-8')).digest()
    # A bound SQLite BLOB is distinct from every caller-supplied TEXT key.
    return b'\x01' + digest
