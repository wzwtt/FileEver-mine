"""Shared error types.

The distinction matters: a Cloudflare challenge is not a dead file. FileEver must
never re-upload a file just because a browser session failed to clear a challenge.
"""


class FileEverError(Exception):
    """Base class for expected FileEver errors."""


class NotFound(FileEverError):
    """A missing file response, distinct from an expired upload session."""

    def __init__(self, message: str = "", *, status_code: int = 404):
        super().__init__(message or f"HTTP {status_code}")
        self.status_code = status_code


class Challenge(FileEverError):
    """A Cloudflare/Turnstile challenge or an anti-bot block prevented access."""


class RateLimited(Challenge):
    """The host returned 429 or an explicit rate-limit response."""


class Transient(FileEverError):
    """A temporary network/5xx failure. Retry later, do not repair."""


class SourceReadError(Transient):
    """A ranged download failed before its destination PUT."""


class RangeNotSupported(FileEverError):
    """The direct link does not honour HTTP Range requests."""


class UploadError(FileEverError):
    """An upload failed after retries."""


class SessionExpired(UploadError):
    """The host no longer knows the upload session; a resume cursor is dead.

    Raised when a resumed upload hits an expired/unknown session (410/404 on the
    session location, expired presigned URLs). The service clears the stored
    part cursor so the next run starts the transfer from scratch.
    """


class PartSessionGone(SessionExpired):
    """Multipart storage explicitly rejected a part with 404 or 410."""
