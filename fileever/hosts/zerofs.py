from __future__ import annotations

import math
import time

import httpx

from ..errors import Challenge, PartSessionGone, SessionExpired, Transient, UploadError
from ..http import make_client
from ..util import parallel_map
from .base import HostAdapter, Source, UploadResult, snapshot_state

BASE = "https://zerofs.link"


class ZeroFSAdapter(HostAdapter):
    name = "zerofs"

    def upload(
        self,
        source: Source,
        name: str,
        size: int,
        cursor: dict | None = None,
        on_progress=None,
        progress_cb=None,
    ) -> UploadResult:
        default_part_size = self.config.part_size
        # Match the site's automatic choice above 5 GiB on default settings.
        if size > 5 * 1024**3 and default_part_size == 64 * 1024**2:
            default_part_size *= 2
        with make_client(self.timeout, self.proxy) as client:
            state = self._resume_state(cursor, size)
            if state is None:
                state = self._initiate(client, name, size, default_part_size)

            if progress_cb:
                done = 0
                if state["mode"] == "multi":
                    done = len(state.get("etags") or {})
                elif state.get("put_done"):
                    done = 1
                progress_cb("start", done, int(state.get("part_count") or 1))

            if state["mode"] == "single":
                self._finish_single(client, source, size, state, on_progress, progress_cb)
            else:
                self._finish_multi(client, source, size, state, on_progress, progress_cb)

            complete = self._complete(client, state)
            if complete.status_code in (404, 410):
                raise SessionExpired(f"ZeroFS upload session gone (HTTP {complete.status_code})")
            if complete.status_code in (401, 403, 429):
                raise Challenge(f"ZeroFS complete HTTP {complete.status_code}")
            if complete.status_code >= 400:
                raise UploadError(f"ZeroFS complete HTTP {complete.status_code}: {complete.text[:200]}")
            result = complete.json()
            file_id = result.get("file_id")
            if not file_id:
                raise UploadError(f"ZeroFS complete response missing file_id: {result}")
            return UploadResult(id=str(file_id), url=f"{BASE}/f/{file_id}/", size=size)

    # ------------------------------------------------------------------
    # Init / resume state
    # ------------------------------------------------------------------

    def _resume_state(self, cursor: dict | None, size: int) -> dict | None:
        """Reuse a persisted cursor only when it matches this exact transfer."""
        if not isinstance(cursor, dict) or cursor.get("v") != 1:
            return None
        mode = cursor.get("mode")
        completion_token = cursor.get("completion_token")
        if not completion_token:
            return None
        if mode == "single":
            if not cursor.get("url"):
                return None
            return cursor
        if mode == "multi":
            part_size = int(cursor.get("part_size") or 0)
            part_urls = cursor.get("part_urls") or []
            expected = math.ceil(size / part_size) if part_size > 0 else 0
            if part_size <= 0 or len(part_urls) != expected:
                return None
            return cursor
        return None

    def _initiate(self, client: httpx.Client, name: str, size: int, part_size: int) -> dict:
        part_count = max(1, math.ceil(size / part_size))
        body = {
            "filename": name,
            "file_size": size,
            "folder_id": None,
            "content_type": "application/octet-stream",
            "bucket_code": self.cfg.get("bucket_code") or "e3",
            "note": "",
            "token": "",
            "chunk_size": part_size,
            "part_count": part_count,
        }
        try:
            init = client.post(
                f"{BASE}/api/initiate-upload/",
                json=body,
                headers={"Referer": f"{BASE}/", "Origin": BASE},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise Transient(f"ZeroFS init failed: {exc}") from exc
        if init.status_code in (401, 403, 429):
            raise Challenge(f"ZeroFS init HTTP {init.status_code}")
        if init.status_code >= 400:
            raise UploadError(f"ZeroFS init HTTP {init.status_code}: {init.text[:200]}")
        data = init.json()
        completion_token = data.get("completion_token")
        if not completion_token:
            raise UploadError(f"ZeroFS init response missing completion_token: {data}")
        ssec = _ssec_headers(data)
        if data.get("upload_type") == "single":
            url = data.get("url")
            if not url:
                raise UploadError("ZeroFS single upload response missing url")
            state = {
                "v": 1,
                "mode": "single",
                "url": url,
                "completion_token": completion_token,
                "ssec": ssec,
                "put_done": False,
                "part_size": part_size,
                "part_count": 1,
            }
        else:
            part_urls = data.get("part_urls") or []
            if not part_urls:
                raise UploadError("ZeroFS multipart response missing part_urls")
            part_size = int(data.get("chunk_size", part_size))
            if part_size <= 0 or part_size > 1024**3 or len(part_urls) != math.ceil(size / part_size):
                raise UploadError("ZeroFS init invalid multipart geometry")
            state = {
                "v": 1,
                "mode": "multi",
                "completion_token": completion_token,
                "ssec": ssec,
                "part_size": part_size,
                "part_count": len(part_urls),
                "part_urls": list(part_urls),
                "etags": {},
            }
        return state

    # ------------------------------------------------------------------
    # Part transfers
    # ------------------------------------------------------------------

    def _finish_single(self, client: httpx.Client, source: Source, size: int, state: dict, on_progress, progress_cb=None) -> None:
        if state.get("put_done"):
            return
        chunk = source.read(0, size)
        if len(chunk) != size:
            raise UploadError("Short source read")
        put = client.put(state["url"], content=chunk, headers=state["ssec"], timeout=max(self.timeout, 300))
        if put.status_code in (401, 403, 404, 410):
            raise SessionExpired(f"ZeroFS upload rejected (HTTP {put.status_code})")
        if put.status_code >= 400:
            raise UploadError(f"ZeroFS single PUT HTTP {put.status_code}")
        state["put_done"] = True
        if on_progress:
            on_progress(snapshot_state(state))
        if progress_cb:
            progress_cb("part", 1, 1)

    def _finish_multi(self, client: httpx.Client, source: Source, size: int, state: dict, on_progress, progress_cb=None) -> None:
        part_size = int(state["part_size"])
        part_urls = list(state["part_urls"])
        etags = {str(k): v for k, v in (state.get("etags") or {}).items()}
        state["etags"] = etags

        def upload_part(indexed: tuple[int, dict | str]) -> dict:
            index, info = indexed
            if etags.get(str(index)):
                return {}
            offset, length = index * part_size, min(part_size, size - index * part_size)
            if length <= 0:
                raise UploadError(f"ZeroFS invalid part {index}")
            chunk = source.read(offset, length)
            if len(chunk) != length:
                raise UploadError("Short source read")
            url = info if isinstance(info, str) else info.get("url")
            if not url:
                raise UploadError(f"ZeroFS part {index} has no url")
            part_number = index + 1 if isinstance(info, str) else int(info.get("part_number") or index + 1)
            last_error: Exception | None = None
            for attempt in range(1, 4):
                try:
                    part = client.put(
                        url,
                        content=chunk,
                        headers=state["ssec"],
                        timeout=max(self.timeout, 300),
                    )
                    # A part PUT is not a published listing. Retry only this
                    # part unless storage explicitly discarded the upload.
                    if (part.status_code == 404 and attempt < 3
                            and "NoSuchUpload" not in part.text[:1024]):
                        raise Transient(f"ZeroFS part {part_number} HTTP 404")
                    if part.status_code in (401, 403, 404, 410):
                        error = PartSessionGone if part.status_code in (404, 410) else SessionExpired
                        raise error(
                            f"ZeroFS part {part_number} rejected (HTTP {part.status_code})"
                        )
                    if part.status_code in (408, 429) or part.status_code >= 500:
                        raise Transient(f"ZeroFS part {part_number} HTTP {part.status_code}")
                    if part.status_code >= 400:
                        raise UploadError(f"ZeroFS part {part_number} HTTP {part.status_code}")
                    etag = (part.headers.get("etag") or "").strip('"')
                    if not etag:
                        raise UploadError(f"ZeroFS part {part_number} response missing ETag")
                    etags[str(index)] = etag
                    if on_progress:
                        on_progress(snapshot_state(state))
                    if progress_cb:
                        progress_cb("part", len(etags), len(part_urls))
                    return {"part_number": part_number, "etag": etag}
                except (Transient, httpx.TransportError) as exc:
                    last_error = exc
                    if attempt >= 3:
                        break
                    time.sleep(1.5 * attempt)
            if isinstance(last_error, Transient):
                raise last_error
            raise UploadError(f"ZeroFS part {part_number} failed: {type(last_error).__name__}") from last_error

        parallel_map(upload_part, enumerate(part_urls), workers=self.config.transfer_workers(part_size),
                     item_bytes=part_size)

        missing = [i for i in range(len(part_urls)) if not etags.get(str(i))]
        if missing:
            raise UploadError(f"ZeroFS parts missing ETag: {missing[:5]}")

    def _complete(self, client: httpx.Client, state: dict):
        headers = {"Referer": f"{BASE}/", "Origin": BASE}
        if state["mode"] == "single":
            return client.post(
                f"{BASE}/api/complete-single-upload/",
                json={"completion_token": state["completion_token"]},
                headers=headers,
                timeout=self.timeout,
            )
        part_urls = list(state["part_urls"])
        etags = state["etags"]
        parts = []
        for index, info in enumerate(part_urls):
            part_number = index + 1 if isinstance(info, str) else int(info.get("part_number") or index + 1)
            parts.append({"part_number": part_number, "etag": etags[str(index)]})
        return client.post(
            f"{BASE}/api/complete-multipart-upload/",
            json={"completion_token": state["completion_token"], "parts": parts},
            headers=headers,
            timeout=self.timeout,
        )


def _ssec_headers(data: dict) -> dict[str, str]:
    algorithm = data.get("ssec_algorithm")
    key = data.get("ssec_key")
    key_md5 = data.get("ssec_key_md5")
    if not (algorithm and key and key_md5):
        return {}
    return {
        "x-amz-server-side-encryption-customer-algorithm": str(algorithm),
        "x-amz-server-side-encryption-customer-key": str(key),
        "x-amz-server-side-encryption-customer-key-MD5": str(key_md5),
    }
