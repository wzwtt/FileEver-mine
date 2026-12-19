"""Protect temporary upload credentials in the public ledger."""
import base64
import hashlib
import hmac
import json

from cryptography.fernet import Fernet

from .anon import redaction_key


def _cipher(key, record_key, host):
    context = f"FileEver cursor v1:{record_key}:{host}".encode()
    return Fernet(base64.urlsafe_b64encode(hmac.digest(key, context, hashlib.sha256)))


def seal(state, record_key, host):
    if not state or "sealed" in state:
        return state
    if set(state) <= {"v", "part_size", "part_count", "done"}:
        return state
    key = redaction_key()
    if not key:
        return None
    token = _cipher(key, record_key, host).encrypt(json.dumps(state).encode())
    return {"sealed": token.decode()}


def unseal(state, record_key, host):
    if not state or "sealed" not in state:
        return state
    key = redaction_key()
    if not key:
        raise ValueError("FILEEVER_NAME_KEY required for resume")
    return json.loads(_cipher(key, record_key, host).decrypt(state["sealed"].encode()))
