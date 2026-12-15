"""Optional Turnstile solver APIs (opt-in, paid, community-standard fallback).

Turnstile widgets on ZeroFS/VikingFile are per-page and datacenter IPs
(GitHub Actions) score badly, so the free browser path can loop forever.
Solver APIs return a widget token for (sitekey, page URL) server-side in
~250 ms; the caller injects it into the page (see browser.py).

Enable with exactly one of:
- ``CAPSOLVER_API_KEY``   (CapSolver, TurnstileTaskProxyLess)
- ``TWOCAPTCHA_API_KEY``  (2Captcha, method=turnstile)

Tokens are single-use and short-lived; never cache them.
"""

from __future__ import annotations

import os
import re
import time

import httpx


def extract_sitekey(html: str) -> str | None:
    """Pull the Turnstile sitekey out of a page (static or rendered DOM)."""
    for pattern in (
        r"data-sitekey=[\"']([0-9A-Za-z_-]{10,})[\"']",
        r"sitekey[\"']?\s*[:=]\s*[\"']([0-9A-Za-z_-]{10,})[\"']",
        r"(0x[0-9A-Za-z]{20,})",
    ):
        m = re.search(pattern, html or "")
        if m:
            return m.group(1)
    return None


def get_turnstile_token(sitekey: str, page_url: str, timeout: float = 240.0) -> str | None:
    """Resolve a Turnstile token via the configured solver, or None."""
    key = (os.environ.get("CAPSOLVER_API_KEY") or "").strip()
    if key:
        return _capsolver(key, sitekey, page_url, timeout)
    key = (os.environ.get("TWOCAPTCHA_API_KEY") or "").strip()
    if key:
        return _twocaptcha(key, sitekey, page_url, timeout)
    return None


def solver_configured() -> bool:
    return bool((os.environ.get("CAPSOLVER_API_KEY") or "").strip()
                or (os.environ.get("TWOCAPTCHA_API_KEY") or "").strip())


def _capsolver(key: str, sitekey: str, page_url: str, timeout: float) -> str | None:
    with httpx.Client(timeout=30) as client:
        try:
            resp = client.post(
                "https://api.capsolver.com/createTask",
                json={
                    "clientId": "FileEver",
                    "task": {
                        "type": "AntiTurnstileTaskProxyLess",
                        "websiteURL": page_url,
                        "websiteKey": sitekey,
                    },
                },
                headers={"Authorization": f"Bearer {key}"},
            )
            task_id = (resp.json() or {}).get("taskId")
        except Exception:
            return None
        if not task_id:
            return None
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(3)
            try:
                result = client.post(
                    "https://api.capsolver.com/getTaskResult",
                    json={"taskId": task_id},
                    headers={"Authorization": f"Bearer {key}"},
                ).json()
            except Exception:
                continue
            status = (result or {}).get("status")
            if status == "ready":
                return ((result.get("solution") or {}).get("token")) or None
            if status in ("failed", "error"):
                return None
    return None


def _twocaptcha(key: str, sitekey: str, page_url: str, timeout: float) -> str | None:
    with httpx.Client(timeout=30) as client:
        try:
            resp = client.get(
                "https://api.2captcha.com/in.php",
                params={
                    "key": key,
                    "method": "turnstile",
                    "sitekey": sitekey,
                    "pageurl": page_url,
                    "json": "1",
                },
            )
            data = resp.json()
        except Exception:
            return None
        if data.get("status") != 1:
            return None
        task_id = data.get("request")
        if not task_id:
            return None
        deadline = time.time() + timeout
        time.sleep(10)
        while time.time() < deadline:
            try:
                res = client.get(
                    "https://api.2captcha.com/res.php",
                    params={"key": key, "action": "get", "id": task_id, "json": "1"},
                ).json()
            except Exception:
                time.sleep(5)
                continue
            if res.get("status") == 1:
                return res.get("request")
            if "CAPCHA_NOT_READY" not in (res.get("request") or ""):
                return None
            time.sleep(5)
    return None
