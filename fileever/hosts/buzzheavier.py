from __future__ import annotations

import time

import httpx

from ..errors import Challenge, SessionExpired, Transient, UploadError
from ..http import make_client
from ..util import chunk_ranges, parallel_map
from .base import HostAdapter, Source, UploadResult, snapshot_state, valid_cursor

API = "https://buzzheavier.com/api/upload"


class BuzzheavierAdapter(HostAdapter):
    name = "buzzheavier"

    def _headers(self) -> dict[str, str]:
        account = (self.cfg.get("account_id") or "").strip()
        return {"Authorization": f"Bearer {account}"} if account else {}

    def upload(
        self,
        source: Source,
        name: str,
        size: int,
        cursor: dict | None = None,
        on_progress=None,
        progress_cb=None,
    ) -> UploadResult:
        part_size = self.config.part_size
        ranges = chunk_ranges(size, part_size)
        state = valid_cursor(cursor, part_size=part_size, part_count=len(ranges))
        with make_client(self.timeout, self.proxy) as client:
            if state is None:
                try:
                    response = client.post(API, json={"name": name}, headers=self._headers(), timeout=self.timeout)
                except httpx.HTTPError as exc:
                    raise Transient(f"Buzzheavier init failed: {exc}") from exc
                if response.status_code in (401, 403, 429):
                    raise Challenge(f"Buzzheavier init HTTP {response.status_code}")
                if response.status_code >= 400:
                    raise UploadError(f"Buzzheavier init HTTP {response.status_code}: {response.text[:200]}")
                payload = response.json()
                data = payload.get("data") or {}
                upload_id = data.get("id")
                location = data.get("location")
                if not upload_id or not location:
                    raise UploadError(f"Buzzheavier init response missing fields: {payload}")
                state = {
                    "v": 1,
                    "upload_id": str(upload_id),
                    "location": location,
                    "part_size": part_size,
                    "part_count": len(ranges),
                    "done": [],
                }
            else:
                upload_id = state["upload_id"]
                location = state["location"]
            if progress_cb:
                progress_cb("start", len(state["done"]), len(ranges))

            def upload_part(indexed: tuple[int, tuple[int, int]]) -> None:
                index, (offset, length) = indexed
                if index in state["done"]:
                    return
                chunk = source.read(offset, length)
                if len(chunk) != length:
                    raise UploadError(f"Short read at part {index + 1}: {len(chunk)} != {length}")
                last_error: Exception | None = None
                for attempt in range(1, 4):
                    try:
                        part = client.patch(
                            location,
                            content=chunk,
                            headers={
                                **self._headers(),
                                "Content-Type": "application/octet-stream",
                                "Upload-Length": str(length),
                                "Upload-Part-Number": str(index + 1),
                            },
                            timeout=self.timeout,
                        )
                        if part.status_code in (200, 204):
                            state["done"].append(index)
                            if on_progress:
                                on_progress(snapshot_state(state))
                            if progress_cb:
                                progress_cb("part", len(state["done"]), len(ranges))
                            return
                        if part.status_code in (404, 410):
                            raise SessionExpired(f"Buzzheavier upload session gone (HTTP {part.status_code})")
                        if part.status_code in (401, 403, 429):
                            raise Challenge(f"Buzzheavier part HTTP {part.status_code}")
                        if part.status_code >= 500:
                            raise Transient(f"Buzzheavier part HTTP {part.status_code}")
                        raise UploadError(f"Buzzheavier part HTTP {part.status_code}: {part.text[:200]}")
                    except (Transient, httpx.TransportError) as exc:
                        last_error = exc
                        if attempt >= 3:
                            break
                        time.sleep(1.5 * attempt)
                raise UploadError(f"Buzzheavier part {index + 1} failed: {last_error}")

            parallel_map(upload_part, enumerate(ranges), workers=self.config.transfer_workers(part_size),
                         item_bytes=part_size)

            complete = client.post(f"{API}/{upload_id}", headers=self._headers(), timeout=self.timeout)
            if complete.status_code in (404, 410):
                raise SessionExpired(f"Buzzheavier upload session gone (HTTP {complete.status_code})")
            if complete.status_code in (401, 403, 429):
                raise Challenge(f"Buzzheavier complete HTTP {complete.status_code}")
            if complete.status_code >= 400:
                raise UploadError(f"Buzzheavier complete HTTP {complete.status_code}: {complete.text[:200]}")
            final = (complete.json().get("data") or {})
            final_id = final.get("id") or upload_id
            return UploadResult(id=str(final_id), url=f"https://buzzheavier.com/{final_id}", size=size)
