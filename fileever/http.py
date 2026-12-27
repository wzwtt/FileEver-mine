from __future__ import annotations

import re
import time
from typing import Any

import httpx

from .errors import Challenge, FileEverError, NotFound, RangeNotSupported, RateLimited, Transient
from .util import backoff, sample_hash

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def make_client(timeout: float = 60, proxy: str | None = None, headers: dict[str, str] | None = None) -> httpx.Client:
    base_headers = {"User-Agent": DEFAULT_UA, "Accept": "*/*"}
    if headers:
        base_headers.update(headers)
    return httpx.Client(
        timeout=httpx.Timeout(timeout, connect=min(20.0, timeout)),
        follow_redirects=True,
        headers=base_headers,
        proxy=proxy,
    )


def raise_for_status(response: httpx.Response, *, allow_redirects: bool = True) -> None:
    status = response.status_code
    if status in (404, 410):
        raise NotFound(status_code=status)
    if status == 429:
        raise RateLimited(f"HTTP {status}")
    if status in (401, 403):
        raise Challenge(f"HTTP {status}")
    if status in (408, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524):
        raise Transient(f"HTTP {status}")
    if status >= 400 and not (allow_redirects and status in (301, 302, 303, 307, 308)):
        raise FileEverError(f"HTTP {status}: {response.text[:200]}")


def read_range(
    client: httpx.Client,
    url: str,
    start: int,
    end: int,
    headers: dict[str, str] | None = None,
) -> bytes:
    """Read an inclusive byte range without buffering a full-body 200 response."""
    req_headers = dict(headers or {})
    req_headers["Range"] = f"bytes={start}-{end}"
    req_headers["Accept-Encoding"] = "identity"
    with client.stream("GET", url, headers=req_headers) as response:
        status = response.status_code
        if status == 206:
            expected = end - start + 1
            span = response.headers.get("content-range", "")
            if not re.fullmatch(fr"bytes {start}-{end}/[0-9]+", span, re.I) or int(span.split("/")[1]) <= end:
                raise Transient("unexpected Content-Range")
            body = bytearray()
            for chunk in response.iter_bytes(65536):
                if len(body) + len(chunk) > expected:
                    raise Transient("oversized range")
                body.extend(chunk)
            if len(body) != expected:
                raise Transient("truncated range")
            return bytes(body)
        if status == 200:
            if start == 0 and end == 0:
                for chunk in response.iter_bytes(1):
                    return chunk[:1]
                return b""
            raise RangeNotSupported("Server ignored Range and returned 200")
        if status in (404, 410):
            raise NotFound(status_code=status)
        if status == 429:
            raise RateLimited(f"HTTP {status}")
        if status in (401, 403):
            raise Challenge(f"HTTP {status}")
        if status in (408, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524):
            raise Transient(f"HTTP {status}")
        raise FileEverError(f"HTTP {status}")


def read_range_retry(
    client: httpx.Client,
    url: str,
    start: int,
    end: int,
    headers: dict[str, str] | None = None,
    attempts: int = 3,
) -> bytes:
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return read_range(client, url, start, end, headers)
        except (Transient, httpx.TransportError) as exc:
            last = exc
            if attempt >= attempts:
                break
            time.sleep(backoff(attempt))
    assert last is not None
    raise last


def probe_range(client: httpx.Client, url: str, headers: dict[str, str] | None = None) -> int | None:
    """GET bytes 0-0 and return the total size from Content-Range/Length.

    HEAD is unreliable on some S3-backed download links (HEAD can be 403 while
    GET works), so the readability probe uses the same GET+Range path as transfers.
    """
    req_headers = dict(headers or {})
    req_headers["Range"] = "bytes=0-0"
    req_headers["Accept-Encoding"] = "identity"
    with client.stream("GET", url, headers=req_headers) as response:
        status = response.status_code
        if status in (404, 410):
            raise NotFound(status_code=status)
        if status == 429:
            raise RateLimited(f"HTTP {status}")
        if status in (401, 403):
            raise Challenge(f"HTTP {status}")
        if status in (408, 425, 500, 502, 503, 504, 520, 521, 522, 523, 524):
            raise Transient(f"HTTP {status}")
        if status not in (200, 206):
            raise FileEverError(f"HTTP {status}")

        if status == 206:
            match = re.fullmatch(r"bytes 0-0/([0-9]+)", response.headers.get("content-range", ""), re.I)
            if not match:
                raise Transient("invalid probe range")
            total = int(match[1])
        else:
            length = response.headers.get("content-length", "")
            total = int(length) if length.isdecimal() else None
        if not next(response.iter_bytes(1), None):
            raise Transient("empty probe response")
        return total


def head_size(client: httpx.Client, url: str, headers: dict[str, str] | None = None) -> int | None:
    response = client.head(url, headers=headers or {})
    if response.status_code in (404, 410):
        raise NotFound(status_code=response.status_code)
    if response.status_code in (401, 403, 429):
        raise_for_status(response)
    if response.status_code >= 400:
        raise Transient(f"HTTP {response.status_code}")
    value = response.headers.get("content-length")
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def sample_windows_from_http(
    client: httpx.Client,
    url: str,
    size: int,
    headers: dict[str, str] | None = None,
    window: int = 65536,
) -> tuple[bytes, bytes]:
    """Read the first/last sample windows without buffering the file."""
    first = read_range_retry(client, url, 0, min(window, max(0, size)) - 1, headers) if size > 0 else b""
    last = b""
    if size > window:
        last = read_range_retry(client, url, max(0, size - window), size - 1, headers)
    return first, last


def sample_from_http(
    client: httpx.Client,
    url: str,
    size: int,
    headers: dict[str, str] | None = None,
    window: int = 65536,
) -> str:
    first, last = sample_windows_from_http(client, url, size, headers, window)
    return sample_hash(first, last)


def cookie_header(cookies: list[dict[str, Any]]) -> str:
    parts = []
    for cookie in cookies:
        name = cookie.get("name")
        value = cookie.get("value")
        if name and value is not None:
            parts.append(f"{name}={value}")
    return "; ".join(parts)
