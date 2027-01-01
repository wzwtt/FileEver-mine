from __future__ import annotations

import math
import time

import httpx

from ..errors import Challenge, SessionExpired, Transient, UploadError
from ..http import make_client
from ..util import parallel_map
from .base import HostAdapter, Source, UploadResult, snapshot_state

BASE = "https://vikingfile.com"


class VikingFileAdapter(HostAdapter):
    name = "vikingfile"

    def upload(
        self,
        source: Source,
        name: str,
        size: int,
        cursor: dict | None = None,
        on_progress=None,
        progress_cb=None,
    ) -> UploadResult:
        with make_client(self.timeout, self.proxy) as client:
            state = self._resume_state(cursor, size)
            if state is None:
                state = self._initiate(client, size)
            upload_id = state["upload_id"]
            key = state["key"]
            part_size = int(state["part_size"])
            urls = list(state["urls"])
            etags = {str(k): v for k, v in (state.get("etags") or {}).items()}
            state["etags"] = etags
            if progress_cb:
                progress_cb("start", len(etags), len(urls))

            # VikingFile may hand out 1 GB parts. Upload one at a time in that case
            # so memory stays bounded on a 7 GB runner.
            workers = self.config.transfer_workers(part_size)

            def upload_part(indexed: tuple[int, str]) -> dict:
                index, url = indexed
                if etags.get(str(index)):
                    return {}
                offset = index * part_size
                length = min(part_size, size - offset)
                if length <= 0:
                    raise UploadError(f"VikingFile invalid part {index}")
                chunk = source.read(offset, length)
                if len(chunk) != length:
                    raise UploadError("Short source read")
                last_error: Exception | None = None
                for attempt in range(1, 4):
                    try:
                        part = client.put(url, content=chunk, timeout=max(self.timeout, 600))
                        if part.status_code in (401, 403, 404, 410):
                            raise SessionExpired(
                                f"VikingFile part rejected (HTTP {part.status_code}); presigned URLs may have expired"
                            )
                        if part.status_code >= 500:
                            raise Transient(f"VikingFile part {index + 1} HTTP {part.status_code}")
                        if part.status_code >= 400:
                            raise UploadError(f"VikingFile part HTTP {part.status_code}: {part.text[:200]}")
                        etag = (part.headers.get("etag") or "").strip('"')
                        if not etag:
                            raise UploadError("VikingFile part response missing ETag")
                        etags[str(index)] = etag
                        if on_progress:
                            on_progress(snapshot_state(state))
                        if progress_cb:
                            progress_cb("part", len(etags), len(urls))
                        return {"PartNumber": index + 1, "ETag": etag}
                    except (Transient, httpx.TransportError) as exc:
                        last_error = exc
                        if attempt >= 3:
                            break
                        time.sleep(1.5 * attempt)
                raise UploadError(f"VikingFile part {index + 1} failed: {last_error}")

            parallel_map(upload_part, enumerate(urls), workers=workers, item_bytes=part_size)

            missing = [i for i in range(len(urls)) if not etags.get(str(i))]
            if missing:
                raise UploadError(f"VikingFile parts missing ETag: {missing[:5]}")

            form = {
                "key": key,
                "uploadId": upload_id,
                "name": name,
                "user": self.cfg.get("user") or "",
            }
            for index in range(len(urls)):
                form[f"parts[{index}][PartNumber]"] = str(index + 1)
                form[f"parts[{index}][ETag]"] = str(etags[str(index)])
            # Keep the same multipart upload ID and ordered ETags. A
            # temporary server error must not restart the data transfer.
            for attempt in range(3):
                complete = client.post(f"{BASE}/api/complete-upload", data=form,
                                       timeout=max(self.timeout, 180))
                if complete.status_code not in (500, 502, 503, 504) or attempt == 2:
                    break
                time.sleep(5 * (attempt + 1))
            if complete.status_code in (404, 410):
                raise SessionExpired(f"VikingFile upload session gone (HTTP {complete.status_code})")
            if complete.status_code in (401, 403, 429):
                raise Challenge(f"VikingFile complete HTTP {complete.status_code}")
            if complete.status_code >= 400:
                raise UploadError(f"VikingFile complete HTTP {complete.status_code}: {complete.text[:200]}")
            result = complete.json()
            file_hash = result.get("hash")
            if not file_hash:
                raise UploadError(f"VikingFile complete response missing hash: {result}")
            return UploadResult(
                id=str(file_hash),
                url=str(result.get("url") or f"{BASE}/f/{file_hash}"),
                size=size,
            )

    # ------------------------------------------------------------------
    # Init / resume state
    # ------------------------------------------------------------------

    def _initiate(self, client: httpx.Client, size: int) -> dict:
        try:
            init = client.post(
                f"{BASE}/api/get-upload-url",
                data={"size": str(size)},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise Transient(f"VikingFile init failed: {exc}") from exc
        if init.status_code in (401, 403, 429):
            raise Challenge(f"VikingFile init HTTP {init.status_code}")
        if init.status_code >= 400:
            raise UploadError(f"VikingFile init HTTP {init.status_code}: {init.text[:200]}")
        data = init.json()
        upload_id = data.get("uploadId")
        key = data.get("key")
        urls = data.get("urls") or []
        part_size = int(data.get("partSize") or 0)
        if not upload_id or not key or not urls or part_size <= 0:
            raise UploadError(f"VikingFile init response incomplete: {data}")
        return {
            "v": 1,
            "upload_id": str(upload_id),
            "key": str(key),
            "part_size": part_size,
            "urls": [str(u) for u in urls],
            "etags": {},
        }

    def _resume_state(self, cursor: dict | None, size: int) -> dict | None:
        if not isinstance(cursor, dict) or cursor.get("v") != 1:
            return None
        part_size = int(cursor.get("part_size") or 0)
        urls = cursor.get("urls") or []
        expected = math.ceil(size / part_size) if part_size > 0 else 0
        if not cursor.get("upload_id") or not cursor.get("key"):
            return None
        if part_size <= 0 or len(urls) != expected:
            return None
        return cursor

    def exists(self, file_hash: str) -> dict | None:
        with make_client(self.timeout, self.proxy) as client:
            response = client.post(f"{BASE}/api/check-file", data={"hash": file_hash}, timeout=self.timeout)
        if response.status_code in (404, 410):
            return None
        if response.status_code in (401, 403, 429):
            raise Challenge(f"VikingFile check HTTP {response.status_code}")
        if response.status_code >= 400:
            raise Transient(f"VikingFile check HTTP {response.status_code}")
        payload = response.json()
        if isinstance(payload, list):
            for item in payload:
                if item.get("exist"):
                    return item
            return None
        return payload if payload.get("exist") else None
