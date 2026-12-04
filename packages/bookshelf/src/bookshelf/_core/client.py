"""Unified client for the Bookshelf SDK.

Every method is a logic-free shell over the I/O-free ``build_*``/``parse_*`` pair for its operation.
The httpx transport is created lazily on first use, and the client is long-lived by design.
The client is designed to be reused across multiple operations so the transport is kept open while in scope.
"""

import logging
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Self
from uuid import UUID

import httpx

from bookshelf._core import ops
from bookshelf._core.config import UNSET, AuthInput, resolve_auth, resolve_base_url
from bookshelf._core.errors import TransportError, error_from_response
from bookshelf._core.resolution import ResolvedCredential, resolve_credential
from bookshelf._core.retry import DOWNLOAD_RETRY, RetryPolicy, parse_retry_after
from bookshelf._core.types import (
    ApiRequest,
    ApiResponse,
    DataFormat,
    DataPayload,
    NotModified,
)
from bookshelf._generated import models

_USER_AGENT = "bookshelf-python"

logger = logging.getLogger(__name__)

# A host that is down or blackholed fails here first, so this caps how long it takes to say so.
_CONNECT_TIMEOUT = 10.0


def _public_url(url: httpx.URL) -> str:
    """Drop the query string, which carries the signature of a presigned URL."""
    return str(url.copy_with(query=None, fragment=None))


def _failure_reason(request: httpx.Request, exc: httpx.TransportError) -> str:
    timeouts = request.extensions.get("timeout", {})
    if isinstance(exc, httpx.ReadTimeout) and timeouts.get("read") is not None:
        return f"no response within {timeouts['read']:g}s"
    if isinstance(exc, httpx.WriteTimeout) and timeouts.get("write") is not None:
        return f"the receiver accepted no bytes for {timeouts['write']:g}s"
    return str(exc) or type(exc).__name__


def _describe(request: httpx.Request) -> str:
    target = f"{request.method} {_public_url(request.url)}"
    size = len(request.content)
    return f"{target} ({size / 1024**2:.1f} MiB body)" if size else target


def _transport_error(
    request: httpx.Request, exc: httpx.TransportError, *, attempts: int = 1
) -> TransportError:
    tries = f" after {attempts} attempts" if attempts > 1 else ""
    return TransportError(f"{_describe(request)} failed{tries}: {_failure_reason(request, exc)}")


def _resumes_at(response: httpx.Response, offset: int) -> bool:
    """Whether ``response`` carries the bytes from ``offset`` on, rather than the whole body again."""
    if offset == 0:
        return True
    if response.status_code != httpx.codes.PARTIAL_CONTENT:
        return False
    content_range: str = response.headers.get("content-range", "")
    return content_range.startswith(f"bytes {offset}-")


class BookshelfClient:
    """Long-lived client over one httpx transport.

    ``auth`` accepts any :class:`httpx.Auth` (including the credential providers),
    a bare token string, or ``None`` for explicit unauthenticated access.
    When omitted, ambient credentials are resolved
    (``$BOOKSHELF_TOKEN``, then client-credential env vars, then stored login).
    ``base_url`` falls back to ``$BOOKSHELF_URL`` (or its deprecated alias ``$BOOKSHELF_API_URL``)
    and then the production URL.
    """

    def __init__(
        self,
        base_url: str | None = None,
        *,
        auth: AuthInput = UNSET,
        timeout: float | None = 30.0,
        # The transport is the test seam: production always leaves it None.
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = resolve_base_url(base_url)
        self._credential: ResolvedCredential | None = None
        if auth is UNSET:
            self._credential = resolve_credential(self._base_url)
            self._auth = self._credential.auth()
        else:
            self._auth = resolve_auth(auth)
        self.verified_user: models.UserResponse | None = None
        """The identity the API last confirmed for this client's credential."""
        self._timeout = timeout
        self._retry = RetryPolicy()
        self._transport = transport
        self._http: httpx.Client | None = None
        self._init_lock = threading.Lock()

    @property
    def base_url(self) -> str:
        """The resolved API root this client talks to."""
        return self._base_url

    @property
    def credential(self) -> ResolvedCredential | None:
        """The ambient credential this client resolved, or ``None`` when ``auth=`` was given."""
        return self._credential

    @property
    def auth(self) -> httpx.Auth | None:
        """The credential requests carry, or ``None`` when they go out anonymously."""
        return self._auth

    def adopt_credential(self, credential: ResolvedCredential) -> None:
        """Replace the credential, including on a transport already opened."""
        # Strict, because a person just logged in and a refused refresh is theirs to see.
        auth = credential.auth(strict=True)
        if auth is None:
            raise ValueError("Only a credential that authenticates can be adopted.")
        self._credential = credential
        self._auth = auth
        self.verified_user = None
        if self._http is not None:
            self._http.auth = auth

    def _httpx_timeout(self, extra: float = 0.0) -> httpx.Timeout:
        if self._timeout is None:
            return httpx.Timeout(None, connect=_CONNECT_TIMEOUT)
        return httpx.Timeout(self._timeout + extra, connect=min(self._timeout, _CONNECT_TIMEOUT))

    @property
    def _http_client(self) -> httpx.Client:
        if self._http is None:
            with self._init_lock:
                if self._http is None:
                    self._http = httpx.Client(
                        base_url=self._base_url,
                        auth=self._auth,
                        timeout=self._httpx_timeout(),
                        headers={"user-agent": _USER_AGENT},
                        transport=self._transport,
                        # A bulk read is answered with a redirect.
                        follow_redirects=True,
                    )
        return self._http

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
            self._http = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @staticmethod
    def _api_response(response: httpx.Response) -> ApiResponse:
        return ApiResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            content=response.content,
            url=_public_url(response.url),
            method=response.request.method,
        )

    def _policy(self, req: ApiRequest) -> RetryPolicy:
        return req.retry or self._retry

    def _response_retry_delay(
        self, req: ApiRequest, attempt: int, response: httpx.Response
    ) -> float | None:
        return self._policy(req).retry_after_response(
            req.method,
            attempt,
            response.status_code,
            retry_after=parse_retry_after(response.headers.get("retry-after")),
            expensive=req.expensive,
        )

    def _transport_retry_delay(
        self, req: ApiRequest, attempt: int, exc: httpx.TransportError
    ) -> float | None:
        if isinstance(exc, httpx.ConnectTimeout | httpx.ReadTimeout):
            # The attempt already waited out the whole timeout, so a replay only multiplies the wait.
            return None
        # A refused connection proves no bytes reached the server, unlike a read or write timeout.
        return self._policy(req).retry_after_transport_error(
            req.method,
            attempt,
            pre_send=isinstance(exc, httpx.ConnectError),
            expensive=req.expensive,
        )

    def _send(self, req: ApiRequest) -> ApiResponse:
        client = self._http_client
        # Every body is bytes in memory, so one request object serves each attempt.
        request = client.build_request(
            req.method,
            req.target,
            params=req.params or None,
            headers=req.headers or None,
            json=req.json_body,
            content=req.content,
            timeout=self._httpx_timeout(req.extra_timeout),
        )
        # A presigned PUT targets object storage: never forward the API credential.
        auth = None if req.unauthenticated else httpx.USE_CLIENT_DEFAULT
        max_attempts = self._policy(req).max_attempts
        attempt = 0
        while True:
            attempt += 1
            started = time.monotonic()
            try:
                response = client.send(request, auth=auth)
            except httpx.TransportError as exc:
                delay = self._transport_retry_delay(req, attempt, exc)
                if delay is None:
                    raise _transport_error(request, exc, attempts=attempt) from exc
                outcome = _failure_reason(request, exc)
            else:
                delay = self._response_retry_delay(req, attempt, response)
                if delay is None:
                    return self._api_response(response)
                outcome = f"HTTP {response.status_code}"
            logger.warning(
                "%s: attempt %d of %d failed after %.1fs (%s), retrying in %.1fs",
                _describe(request),
                attempt,
                max_attempts,
                time.monotonic() - started,
                outcome,
                delay,
            )
            time.sleep(delay)

    def stream_url_to_path(self, url: str, destination: Path) -> None:
        """Stream an API issued content URL to a local path without API credentials.

        A read that fails part way resumes with a range request from the bytes already written.
        Only a failed attempt that wrote nothing counts against the retry budget,
        so a slow download that keeps moving is never cut off.
        A connection that cannot be opened fails at once, as for any other request.
        """
        req = ops.build_get_url(url)
        written = 0
        attempt = 0
        while True:
            attempt += 1
            headers = {"range": f"bytes={written}-"} if written else None
            request = self._http_client.build_request(req.method, url, headers=headers)
            started, before = time.monotonic(), written
            try:
                response = self._http_client.send(request, auth=None, stream=True)
                try:
                    if response.is_success:
                        if not _resumes_at(response, written):
                            written = 0
                            if response.status_code == httpx.codes.PARTIAL_CONTENT:
                                # A range from elsewhere in the body cannot be joined, so ask for all of it.
                                continue
                        with destination.open("ab" if written else "wb") as stream:
                            for chunk in response.iter_bytes():
                                stream.write(chunk)
                                written += len(chunk)
                        return
                    response.read()
                    delay = self._response_retry_delay(req, attempt, response)
                    if delay is None:
                        raise error_from_response(
                            self._api_response(response), declared=False, request_method="GET"
                        )
                    outcome = f"HTTP {response.status_code}"
                finally:
                    response.close()
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                raise _transport_error(request, exc, attempts=attempt) from exc
            except httpx.TransportError as exc:
                if written > before:
                    attempt = 1
                delay = DOWNLOAD_RETRY.retry_after_transport_error(
                    req.method, attempt, pre_send=False
                )
                if delay is None:
                    raise _transport_error(request, exc, attempts=attempt) from exc
                outcome = f"{_failure_reason(request, exc)} at {written / 1024**2:.1f} MiB"
            logger.warning(
                "%s: attempt %d failed after %.1fs (%s), retrying in %.1fs",
                _describe(request),
                attempt,
                time.monotonic() - started,
                outcome,
                delay,
            )
            time.sleep(delay)

    # --- BEGIN GENERATED OPERATIONS ---
    # Generated by packages/bookshelf/scripts/generate_client.py
    # from the build_*/parse_* pairs in bookshelf/_core/ops.py.
    # Everything below this line is overwritten on every run, so never edit it by hand.
    # To add an operation, add its build_*/parse_* pair to ops.py and regenerate.

    def attach_entry(
        self, book_id: str, request: models.BookEntryAttach
    ) -> models.BookEntryAttachResponse:
        return ops.parse_attach_entry(self._send(ops.build_attach_entry(book_id, request)))

    def attach_preview_book(
        self, preview_id: UUID, volume: str, version: str, request: models.PreviewBookUpload
    ) -> models.PreviewDetail:
        return ops.parse_attach_preview_book(
            self._send(ops.build_attach_preview_book(preview_id, volume, version, request))
        )

    def complete_ingest_upload(self, request: models.IngestUploadCompleteRequest) -> None:
        ops.parse_complete_ingest_upload(self._send(ops.build_complete_ingest_upload(request)))

    def complete_preview_upload(
        self, preview_id: UUID, request: models.PreviewUploadCompleteRequest
    ) -> None:
        ops.parse_complete_preview_upload(
            self._send(ops.build_complete_preview_upload(preview_id, request))
        )

    def correct_book(
        self, book_id: str, request: models.BookCorrection
    ) -> models.BookCorrectionResponse:
        return ops.parse_correct_book(self._send(ops.build_correct_book(book_id, request)))

    def create_chart_draft(self, bundle: Mapping[str, object]) -> models.ChartDraftCreated:
        return ops.parse_create_chart_draft(self._send(ops.build_create_chart_draft(bundle)))

    def create_preview(
        self, repository: str, pr_number: int, request: models.PreviewCreate
    ) -> models.PreviewDetail:
        return ops.parse_create_preview(
            self._send(ops.build_create_preview(repository, pr_number, request))
        )

    def create_volume(self, request: models.VolumeCreate) -> models.VolumeResponse:
        return ops.parse_create_volume(self._send(ops.build_create_volume(request)))

    def delete_book(self, book_id: str) -> None:
        ops.parse_delete_book(self._send(ops.build_delete_book(book_id)))

    def delete_volume(self, volume_name: str) -> None:
        ops.parse_delete_volume(self._send(ops.build_delete_volume(volume_name)))

    def draft_book(self, request: models.BookDraftRequest) -> models.BookDetail:
        return ops.parse_draft_book(self._send(ops.build_draft_book(request)))

    def fail_preview(
        self, preview_id: UUID, request: models.PreviewFailRequest
    ) -> models.PreviewDetail:
        return ops.parse_fail_preview(self._send(ops.build_fail_preview(preview_id, request)))

    def get_book(self, book_id: str) -> models.BookResponse:
        return ops.parse_get_book(self._send(ops.build_get_book(book_id)))

    def get_book_resource_facets(
        self,
        book_id: str | UUID,
        resource_name: str,
        *,
        max_values: int | None = None,
        filters: Mapping[str, str | list[str]] | None = None,
    ) -> models.FacetsResponse:
        return ops.parse_get_book_resource_facets(
            self._send(
                ops.build_get_book_resource_facets(
                    book_id, resource_name, max_values=max_values, filters=filters
                )
            )
        )

    def get_book_resource_preview(
        self,
        book_id: str | UUID,
        resource_name: str,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> models.PreviewResponse:
        return ops.parse_get_book_resource_preview(
            self._send(
                ops.build_get_book_resource_preview(
                    book_id, resource_name, limit=limit, offset=offset
                )
            )
        )

    def get_book_resource_schema(
        self,
        book_id: str | UUID,
        resource_name: str,
        *,
        limit: int | None = None,
        offset: int | None = None,
    ) -> models.TimeseriesMetadataResponse:
        return ops.parse_get_book_resource_schema(
            self._send(
                ops.build_get_book_resource_schema(
                    book_id, resource_name, limit=limit, offset=offset
                )
            )
        )

    def get_book_resource_timeseries(
        self,
        book_id: str | UUID,
        resource_name: str,
        *,
        drop: Sequence[str] | None = None,
        limit: int | None = None,
        top_n: int | None = None,
        year_min: int | None = None,
        year_max: int | None = None,
        filters: Mapping[str, str | list[str]] | None = None,
    ) -> models.TimeseriesResponse:
        return ops.parse_get_book_resource_timeseries(
            self._send(
                ops.build_get_book_resource_timeseries(
                    book_id,
                    resource_name,
                    drop=drop,
                    limit=limit,
                    top_n=top_n,
                    year_min=year_min,
                    year_max=year_max,
                    filters=filters,
                )
            )
        )

    def get_catalogue_facets(self) -> models.VolumeFacets:
        return ops.parse_get_catalogue_facets(self._send(ops.build_get_catalogue_facets()))

    def get_current_user(self) -> models.UserResponse:
        return ops.parse_get_current_user(self._send(ops.build_get_current_user()))

    def get_resource(
        self, tracking_id: str | UUID, *, as_of: str | None = None
    ) -> models.ResourceRead:
        return ops.parse_get_resource(self._send(ops.build_get_resource(tracking_id, as_of=as_of)))

    def get_resource_download(
        self, tracking_id: str | UUID, *, expires_in: int | None = None
    ) -> models.DownloadResponse:
        return ops.parse_get_resource_download(
            self._send(ops.build_get_resource_download(tracking_id, expires_in=expires_in))
        )

    def get_url(self, url: str) -> bytes:
        return ops.parse_get_url(self._send(ops.build_get_url(url)))

    def get_volume(self, volume_name: str) -> models.VolumeDetailResponse:
        return ops.parse_get_volume(self._send(ops.build_get_volume(volume_name)))

    def initiate_ingest_upload(
        self, request: models.IngestUploadInitiateRequest
    ) -> models.UploadInitiateResponse | models.UploadAlreadyExistsResponse:
        return ops.parse_initiate_ingest_upload(
            self._send(ops.build_initiate_ingest_upload(request))
        )

    def initiate_preview_upload(
        self, preview_id: UUID, request: models.PreviewUploadInitiateRequest
    ) -> models.UploadInitiateResponse | models.UploadAlreadyExistsResponse:
        return ops.parse_initiate_preview_upload(
            self._send(ops.build_initiate_preview_upload(preview_id, request))
        )

    def invalidate_resource(
        self, tracking_id: str | UUID, request: models.InvalidateRequest
    ) -> models.InvalidateResponse:
        return ops.parse_invalidate_resource(
            self._send(ops.build_invalidate_resource(tracking_id, request))
        )

    def list_book_entries(
        self, book_id: str, *, limit: int | None = None, cursor: str | None = None
    ) -> models.BookEntriesResponse:
        return ops.parse_list_book_entries(
            self._send(ops.build_list_book_entries(book_id, limit=limit, cursor=cursor))
        )

    def list_books(
        self,
        *,
        volume: str | None = None,
        version: str | None = None,
        status: str | None = None,
        latest_only: bool | None = None,
        producer_version: str | None = None,
        config_hash: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> models.BookListResponse:
        return ops.parse_list_books(
            self._send(
                ops.build_list_books(
                    volume=volume,
                    version=version,
                    status=status,
                    latest_only=latest_only,
                    producer_version=producer_version,
                    config_hash=config_hash,
                    limit=limit,
                    offset=offset,
                )
            )
        )

    def list_resource_events(
        self,
        tracking_id: str | UUID,
        *,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> models.RegistrationEventsResponse:
        return ops.parse_list_resource_events(
            self._send(
                ops.build_list_resource_events(
                    tracking_id, since=since, until=until, limit=limit, cursor=cursor
                )
            )
        )

    def list_resources(
        self,
        *,
        volume: str | None = None,
        name: str | None = None,
        hash: str | None = None,
        type: str | None = None,
        tags: Sequence[str] | None = None,
        owner_org_id: str | None = None,
        latest: bool | None = None,
        dedupe: bool | None = None,
        in_book: bool | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> models.ResourceListResponse:
        return ops.parse_list_resources(
            self._send(
                ops.build_list_resources(
                    volume=volume,
                    name=name,
                    hash=hash,
                    type=type,
                    tags=tags,
                    owner_org_id=owner_org_id,
                    latest=latest,
                    dedupe=dedupe,
                    in_book=in_book,
                    limit=limit,
                    cursor=cursor,
                )
            )
        )

    def list_volumes(
        self,
        *,
        q: str | None = None,
        topic: Sequence[str] | None = None,
        keyword: Sequence[str] | None = None,
        region: Sequence[str] | None = None,
        publisher: str | None = None,
        license: str | None = None,
        coverage_year: int | None = None,
        resource_type: str | None = None,
        deprecated: bool | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> models.VolumeListResponse:
        return ops.parse_list_volumes(
            self._send(
                ops.build_list_volumes(
                    q=q,
                    topic=topic,
                    keyword=keyword,
                    region=region,
                    publisher=publisher,
                    license=license,
                    coverage_year=coverage_year,
                    resource_type=resource_type,
                    deprecated=deprecated,
                    limit=limit,
                    offset=offset,
                )
            )
        )

    def publish_book(self, book_id: str) -> models.BookDetail:
        return ops.parse_publish_book(self._send(ops.build_publish_book(book_id)))

    def put_presigned(
        self, url: str, content: bytes, *, content_type: str | None = None
    ) -> str | None:
        return ops.parse_put_presigned(
            self._send(ops.build_put_presigned(url, content, content_type=content_type))
        )

    def query_resource_data(
        self,
        tracking_id: str | UUID,
        *,
        format: DataFormat = "parquet",
        select: str | None = None,
        order: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
        filters: Mapping[str, str] | None = None,
        if_none_match: str | None = None,
    ) -> DataPayload | NotModified:
        return ops.parse_query_resource_data(
            self._send(
                ops.build_query_resource_data(
                    tracking_id,
                    format=format,
                    select=select,
                    order=order,
                    limit=limit,
                    offset=offset,
                    filters=filters,
                    if_none_match=if_none_match,
                )
            )
        )

    def register_resources(
        self, request: models.RegisterResourcesRequest
    ) -> models.RegisterResourcesResponse:
        return ops.parse_register_resources(self._send(ops.build_register_resources(request)))

    def replace_chart_draft(
        self, draft_id: str, bundle: Mapping[str, object]
    ) -> models.ChartDraftCreated:
        return ops.parse_replace_chart_draft(
            self._send(ops.build_replace_chart_draft(draft_id, bundle))
        )

    def replay_bundle(self, request: models.BundleReplayRequest) -> models.BundleReplayResponse:
        return ops.parse_replay_bundle(self._send(ops.build_replay_bundle(request)))

    def seal_preview(self, preview_id: UUID) -> models.PreviewDetail:
        return ops.parse_seal_preview(self._send(ops.build_seal_preview(preview_id)))

    def update_book(self, book_id: str, request: models.BookUpdate) -> models.BookResponse:
        return ops.parse_update_book(self._send(ops.build_update_book(book_id, request)))

    def update_volume(
        self, volume_name: str, request: models.VolumeUpdate
    ) -> models.VolumeResponse:
        return ops.parse_update_volume(self._send(ops.build_update_volume(volume_name, request)))
