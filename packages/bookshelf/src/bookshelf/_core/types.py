"""Request/response value types for the transport core.

``build_*`` functions produce an :class:`ApiRequest` without touching a socket.
The client shells turn it into an httpx request, and hand the wire result back
as an :class:`ApiResponse` for the matching ``parse_*`` function.
"""

from dataclasses import dataclass, field
from typing import Any, Literal

from bookshelf._core.retry import RetryPolicy

DataFormat = Literal["json", "csv", "parquet"]

ACCEPT_BY_FORMAT: dict[DataFormat, str] = {
    "json": "application/json",
    "csv": "text/csv",
    "parquet": "application/parquet",
}

FORMAT_BY_MEDIA_TYPE: dict[str, DataFormat] = {
    media_type: fmt for fmt, media_type in ACCEPT_BY_FORMAT.items()
}


@dataclass(frozen=True, slots=True)
class ApiRequest:
    """A fully described HTTP request, independent of any transport.

    ``path`` is relative to the client base URL unless ``absolute_url`` is set
    (the presigned-PUT case, which targets object storage directly).
    """

    method: str
    path: str
    params: dict[str, str | int | bool | list[str]] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    json_body: Any | None = None
    content: bytes | None = None
    absolute_url: str | None = None
    expensive: bool = False
    """The server may do heavy work for this request, so it is never replayed after a failure there."""
    retry: RetryPolicy | None = None
    """Replaces the client's retry policy for this request."""
    extra_timeout: float = 0.0
    """Seconds added to the client's timeout, for a request whose server work grows with its size."""

    @property
    def target(self) -> str:
        """The URL or path to send to."""
        return self.absolute_url if self.absolute_url is not None else self.path

    @property
    def unauthenticated(self) -> bool:
        """Whether the request bypasses the API credential.

        An absolute URL targets object storage,
        so forwarding the API credential would leak it to a third party.
        """
        return self.absolute_url is not None


@dataclass(frozen=True, slots=True)
class ApiResponse:
    """The transport-independent result of executing an :class:`ApiRequest`.

    ``url`` is the URL that answered, without its query string, so an error can name it safely.
    ``method`` is the method of the request it answers.
    """

    status_code: int
    headers: dict[str, str]
    content: bytes
    url: str | None = None
    method: str | None = None

    @property
    def media_type(self) -> str:
        content_type = self.headers.get("content-type", "")
        return content_type.split(";")[0].strip().lower()

    @property
    def is_success(self) -> bool:
        """Whether the status is 2xx, matching ``httpx.Response.is_success``."""
        return 200 <= self.status_code < 300


@dataclass(frozen=True, slots=True)
class DataPayload:
    """Raw ``/data`` bytes plus the negotiated format, ready for frame conversion."""

    format: DataFormat
    content: bytes
    etag: str | None = None


@dataclass(frozen=True, slots=True)
class NotModified:
    """``/data`` conditional-request outcome: the caller's ETag is still current."""

    etag: str | None = None
