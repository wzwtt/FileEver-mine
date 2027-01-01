"""Authenticated, opt-in Actions checkpoints. No file bytes or source URLs."""
import json
import os
import time
from hashlib import sha256
from pathlib import Path

from .util import atomic_write_json


def checkpoint(record, copy, *, save=False, state=None):
    root = os.getenv("FILEEVER_RESUME_DIR")
    key = os.getenv("FILEEVER_RESUME_KEY")
    if not root or not key or not record.sample_hash:
        return None
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    identity = json.dumps([1, os.getenv("GITHUB_REPOSITORY"), record.key, record.size,
                           record.sample_hash, copy.host, copy.slot, copy.id,
                           os.getenv("ZEROOFS_BUCKET_CODE") if copy.host == "zerofs" else None]).encode()
    path = Path(root) / (sha256(identity).hexdigest() + ".json")
    try:
        cipher = AESGCM(bytes.fromhex(key))
        if save:
            nonce = os.urandom(12)
            data = json.dumps([time.time(), state], separators=(",", ":")).encode()
            atomic_write_json(path, (nonce + cipher.encrypt(nonce, data, identity)).hex())
        elif path.is_file():
            blob = bytes.fromhex(json.loads(path.read_text(encoding="utf-8")))
            created, cursor = json.loads(cipher.decrypt(blob[:12], blob[12:], identity))
            if isinstance(cursor, dict) and 0 <= time.time() - created < 86400:
                return cursor
    except Exception as exc:
        print(f"::warning::Checkpoint unavailable ({type(exc).__name__})", flush=True)
    return None
