"""Wiring smokes for the client: every operation routes through the build/parse core."""

import json
from typing import Any

import httpx
import pytest

from bookshelf._core import client as client_module
from bookshelf._core import ops
from bookshelf._core.client import BookshelfClient
from bookshelf._core.errors import NotFoundError, ServerError, TransportError
from bookshelf._core.retry import RetryPolicy
from bookshelf._generated import models
from tests import _core_payloads as payloads

BASE_URL = "https://bookshelf.test"
ATTEMPTS = RetryPolicy().max_attempts


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take the retry backoff out of the wall clock."""
    monkeypatch.setattr(client_module.time, "sleep", lambda _seconds: None)


def make_client(handler: Any, **kwargs: Any) -> BookshelfClient:
    return BookshelfClient(
        BASE_URL,
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def api_handler(request: httpx.Request) -> httpx.Response:
    routes: dict[tuple[str, str], tuple[int, Any]] = {
        ("POST", "/v1/resources/registrations"): (200, payloads.REGISTERED),
        ("POST", "/v1/books"): (201, payloads.BOOK_DETAIL),
        ("GET", "/v1/books"): (200, payloads.BOOK_LIST),
        ("POST", "/v1/books/b1/publish"): (200, payloads.BOOK_DETAIL),
        ("GET", "/v1/resources"): (200, payloads.RESOURCE_LIST),
    }
    entry = routes.get((request.method, request.url.path))
    if entry is None:
        return httpx.Response(404, json={"detail": "no such route in fixture"})
    status, payload = entry
    return httpx.Response(status, json=payload)


def test_registrations_round_trip() -> None:
    with make_client(api_handler) as client:
        response = client.register_resources(models.RegisterResourcesRequest(items=[]))
    assert isinstance(response, models.RegisterResourcesResponse)
    assert response.atomic is True


def _recording_handler(seen: list[tuple[str, str]], status: int, payload: Any) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if status == 204:
            return httpx.Response(204)
        return httpx.Response(status, json=payload)

    return handler


def test_volume_lifecycle_round_trips() -> None:
    seen: list[tuple[str, str]] = []
    handler = _recording_handler(seen, 201, payloads.VOLUME)

    with make_client(handler) as client:
        created = client.create_volume(
            models.VolumeCreate(
                name="example", discovery=models.VolumeDiscoveryInput(license="MIT")
            )
        )
    assert created.name == "example"
    assert seen == [("POST", "/v1/volumes")]


def test_volume_update_round_trips() -> None:
    seen: list[tuple[str, str]] = []
    handler = _recording_handler(seen, 200, payloads.VOLUME)

    with make_client(handler) as client:
        updated = client.update_volume(
            "example",
            models.VolumeUpdate(discovery=models.VolumeDiscoveryInput(description="units fixed")),
        )
    assert updated.name == "example"
    assert seen == [("PATCH", "/v1/volumes/example")]


def test_deletions_return_nothing() -> None:
    seen: list[tuple[str, str]] = []
    handler = _recording_handler(seen, 204, None)

    with make_client(handler) as client:
        assert client.delete_volume("example") is None
        assert client.delete_book("b1") is None
    assert seen == [("DELETE", "/v1/volumes/example"), ("DELETE", "/v1/books/b1")]


def test_update_book_patches_the_draft() -> None:
    seen: list[tuple[str, str]] = []
    handler = _recording_handler(seen, 200, payloads.BOOK_RESPONSE)

    with make_client(handler) as client:
        updated = client.update_book("b1", models.BookUpdate(metadata={"note": "fixed"}))
    assert updated.id == "b1"
    assert seen == [("PATCH", "/v1/books/b1")]


def test_the_transport_is_opened_lazily() -> None:
    client = make_client(api_handler)
    assert client._http is None
    client.list_books()
    assert client._http is not None
    client.close()


def test_bearer_auth_reaches_the_api() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization", "")
        return httpx.Response(200, json=payloads.BOOK_LIST)

    class Bearer(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Any:
            request.headers["authorization"] = "Bearer test-token"
            yield request

    with make_client(handler, auth=Bearer()) as client:
        client.list_books()
    assert seen["authorization"] == "Bearer test-token"


def test_presigned_put_never_forwards_the_api_credential() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        seen["url"] = str(request.url)
        seen["content"] = request.content
        return httpx.Response(200, headers={"etag": '"p1"'})

    class Bearer(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Any:
            request.headers["authorization"] = "Bearer test-token"
            yield request

    with make_client(handler, auth=Bearer()) as client:
        etag = client.put_presigned("https://s3.test/part1?sig=abc", b"bytes")
    assert etag == '"p1"'
    assert seen["url"] == "https://s3.test/part1?sig=abc"
    assert seen["content"] == b"bytes"
    assert seen["authorization"] is None


def test_transient_5xx_is_retried_then_succeeds() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] < ATTEMPTS:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json=payloads.BOOK_LIST)

    with make_client(handler) as client:
        response = client.list_books()
    assert calls["count"] == ATTEMPTS
    assert response.total == 0


def test_5xx_after_exhausted_retries_raises_server_error() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(503, text="unavailable")

    with make_client(handler) as client, pytest.raises(ServerError):
        client.list_books()
    assert calls["count"] == ATTEMPTS


def test_a_write_is_not_replayed_after_a_5xx() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(502, text="bad gateway")

    with make_client(handler) as client, pytest.raises(ServerError):
        client.register_resources(models.RegisterResourcesRequest(items=[]))
    assert calls["count"] == 1


def test_a_publish_is_not_replayed_after_a_5xx() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(504, text="gateway timeout")

    with make_client(handler) as client, pytest.raises(ServerError):
        client.publish_book("b1")
    assert calls["count"] == 1


def test_a_write_is_not_replayed_after_a_read_timeout() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise httpx.ReadTimeout("timed out waiting for the response")

    with make_client(handler) as client, pytest.raises(TransportError):
        client.register_resources(models.RegisterResourcesRequest(items=[]))
    assert calls["count"] == 1


def test_a_write_is_retried_when_the_connection_never_came_up() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] < ATTEMPTS:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json=payloads.REGISTERED)

    with make_client(handler) as client:
        response = client.register_resources(models.RegisterResourcesRequest(items=[]))
    assert calls["count"] == ATTEMPTS
    assert response.atomic is True


def test_presigned_put_is_still_retried() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] < ATTEMPTS:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, headers={"etag": '"p1"'})

    with make_client(handler) as client:
        etag = client.put_presigned("https://s3.test/part1?sig=abc", b"bytes")
    assert calls["count"] == ATTEMPTS
    assert etag == '"p1"'


def test_permanent_5xx_is_not_retried() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(501, text="not implemented")

    with make_client(handler) as client, pytest.raises(ServerError):
        client.list_books()
    assert calls["count"] == 1


def test_network_failure_retries_then_raises_transport_error() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        raise httpx.ConnectError("connection refused")

    with make_client(handler) as client, pytest.raises(TransportError):
        client.list_books()
    assert calls["count"] == ATTEMPTS


def test_4xx_is_never_retried() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            404,
            json=dict(payloads.PROBLEM_CONFLICT, status=404, title="Not Found", detail="gone"),
            headers={"content-type": "application/problem+json"},
        )

    with (
        make_client(handler) as client,
        pytest.raises(NotFoundError, match="gone"),
    ):
        client.get_book("b1")
    assert calls["count"] == 1


def test_upload_initiate_dedupe_short_circuit_reaches_the_shell() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["hash"].startswith("sha256:")
        return httpx.Response(200, json=payloads.UPLOAD_EXISTS)

    with make_client(handler) as client:
        response = client.initiate_ingest_upload(
            models.IngestUploadInitiateRequest(hash="sha256:" + "0" * 64, size_bytes=10)
        )
    assert isinstance(response, models.UploadAlreadyExistsResponse)


def test_a_data_redirect_is_followed_to_the_stored_bytes() -> None:
    """A bulk read is answered with a redirect, so not following one loses the download."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/v1/resources/r1/data":
            return httpx.Response(302, headers={"location": "https://store.test/signed"})
        return httpx.Response(200, content=b"PAR1", headers={"content-type": "application/parquet"})

    with make_client(handler) as client:
        payload = client.query_resource_data("r1")

    assert payload.content == b"PAR1"
    assert payload.format == "parquet"
    assert seen == [f"{BASE_URL}/v1/resources/r1/data", "https://store.test/signed"]


def test_a_redirect_off_the_api_does_not_carry_the_token() -> None:
    """The signed URL grants its own access, so the bearer must not reach the object store."""
    authorization: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/resources/r1/data":
            authorization["api"] = request.headers.get("authorization")
            return httpx.Response(302, headers={"location": "https://store.test/signed"})
        authorization["store"] = request.headers.get("authorization")
        return httpx.Response(200, content=b"PAR1", headers={"content-type": "application/parquet"})

    class Bearer(httpx.Auth):
        def auth_flow(self, request: httpx.Request) -> Any:
            request.headers["authorization"] = "Bearer secret"
            yield request

    with make_client(handler, auth=Bearer()) as client:
        client.query_resource_data("r1")

    # Both halves matter: dropping auth everywhere would satisfy the second assert alone.
    assert authorization["api"] == "Bearer secret"
    assert authorization["store"] is None


def _replay_request(count: int) -> models.BundleReplayRequest:
    resource = models.ReplayResource(
        name="data", hash="sha256:" + "0" * 64, type=models.ResourceType.tabular
    )
    return models.BundleReplayRequest(
        resources=[resource.model_copy(update={"name": f"data{i}"}) for i in range(count)]
    )


@pytest.mark.parametrize(
    ("timeout", "expected"),
    [(30.0, 30.0 + 3 * ops.REPLAY_SECONDS_PER_RESOURCE), (None, None)],
)
def test_a_replay_waits_longer_for_each_resource(
    timeout: float | None, expected: float | None
) -> None:
    seen: list[dict[str, float | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        body = payloads.BOOK_LIST if request.method == "GET" else payloads.BUNDLE_REPLAYED
        return httpx.Response(200, json=body)

    with make_client(handler, timeout=timeout) as client:
        client.replay_bundle(_replay_request(3))
        client.list_books()
    assert seen[0]["read"] == expected
    assert seen[0]["connect"] == client_module._CONNECT_TIMEOUT
    assert seen[1]["read"] == timeout
