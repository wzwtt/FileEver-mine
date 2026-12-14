"""Optional filename pseudonymization for the public data branch.

The ``data`` branch is public and exposes file names. Setting
``FILEEVER_NAME_KEY`` (any random string, e.g. a GitHub Actions secret) makes
the ledger persist a deterministic pseudonym — ``anon:<16 hex chars>`` derived
from ``HMAC-SHA256(key, name)`` — instead of the plaintext name.

Properties that matter:

- **Deterministic**: the same name always maps to the same pseudonym, so Git
  diffs on the data branch stay small and repeated saves do not churn.
- **Irreversible**: the plaintext name cannot be recovered from the ledger.
  Keep your own ``name -> pseudonym`` note if you need the mapping.
- **Idempotent**: an already-pseudonymized name is never re-hashed.

Uploads still carry the real file name while it is known in the current run
(see ``FileRecord.plain_name``); copies created in later runs are named by
their pseudonym because the plaintext no longer exists anywhere.
"""

from __future__ import annotations

import hmac
import os
from hashlib import sha256

from .util import sample_hash

PREFIX = "anon:"
KEY_ENV = "FILEEVER_NAME_KEY"
_DIGEST_CHARS = 16


def redaction_key() -> bytes | None:
    value = (os.environ.get(KEY_ENV) or "").strip()
    return value.encode("utf-8") if value else None


def is_redacted(name: str | None) -> bool:
    return bool(name) and name.startswith(PREFIX)


def redact(name: str) -> str:
    key = redaction_key()
    if key is None:
        return name
    digest = hmac.new(key, name.encode("utf-8"), sha256).hexdigest()[:_DIGEST_CHARS]
    return f"{PREFIX}{digest}"


def ledger_name(name: str | None) -> str:
    """Name to persist: pseudonym when a key is set and name is plaintext."""
    if not name or is_redacted(name):
        return name or ""
    return redact(name)


_SAMPLE_SEP = b"\x00fileever-sample\x00"
_SAMPLE_V2 = "v2:"


def tag_sample(first: bytes, last: bytes) -> str:
    """Sample hash to persist.

    With a key set this stores an HMAC instead of a bare content digest, so a
    public ledger cannot be used to confirm that a specific file is backed up.
    Tagged "v2:" so legacy plain digests (and the tag itself) stay comparable.
    """
    key = redaction_key()
    if key is None:
        return sample_hash(first, last)
    h = hmac.new(key, first + _SAMPLE_SEP + last, sha256)
    return f"{_SAMPLE_V2}{h.hexdigest()}"


def sample_matches(stored: str | None, first: bytes, last: bytes) -> bool:
    """Compare freshly read sample bytes against the stored sample hash."""
    if not stored:
        return False
    if stored.startswith(_SAMPLE_V2):
        key = redaction_key()
        if key is None:
            return False  # cannot verify a keyed sample without the key
        h = hmac.new(key, first + _SAMPLE_SEP + last, sha256)
        return stored == f"{_SAMPLE_V2}{h.hexdigest()}"
    return stored == sample_hash(first, last)


def upload_pseudonym(name: str | None) -> str:
    """Filename to use when uploading, so host pages do not show real names."""
    from pathlib import Path

    if is_redacted(name):
        core = name.removeprefix(PREFIX)  # stable: same pseudonym, no re-hash
    else:
        key = redaction_key()
        if key is not None:
            core = redact(name or "file").removeprefix(PREFIX)
        else:
            core = sha256((name or "file").encode("utf-8")).hexdigest()[:_DIGEST_CHARS]
    suffix = Path(name or "").suffix or ".bin"
    return f"anon-{core}{suffix}"
