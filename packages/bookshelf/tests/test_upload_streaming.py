"""A file uploads one part at a time from disk, so it is never read into memory whole."""

import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from bookshelf._core.client import BookshelfClient
from bookshelf._core.errors import BookshelfError
from bookshelf._core.hashing import sha256_hex
from bookshelf._produce.uploads import upload_bytes
from bookshelf.publisher.bundle import Bundle, BundleBook
from bookshelf.publisher.replay import replay_bundle
from tests._replay import replay_client

DATA = b"0123456789abcdefghij"
PART = 8


def _plan(size: int) -> dict[str, object]:
    starts = range(0, size, PART)
    return {
        "upload_id": "u1",
        "storage_path": "ingest/org_1/abc",
        "parts": [
            {
                "part_number": n,
                "presigned_url": f"https://s3.example/part{n}?sig=abc",
                "start_byte": start,
                "end_byte": min(start + PART, size),
            }
            for n, start in enumerate(starts, start=1)
        ],
    }


def _client(
    puts: list[bytes],
    initiated: list[dict[str, object]],
    after_put: Callable[[], None] = lambda: None,
) -> BookshelfClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "s3.example":
            puts.append(request.content)
            after_put()
            return httpx.Response(200, headers={"etag": f'"e{len(puts)}"'})
        if request.url.path == "/v1/resources/uploads":
            body = json.loads(request.content)
            initiated.append(body)
            return httpx.Response(200, json=_plan(body["size_bytes"]))
        return httpx.Response(204)

    return BookshelfClient(
        "https://bookshelf.test", auth=None, transport=httpx.MockTransport(handler)
    )


def test_a_path_uploads_each_part_from_its_own_range(tmp_path: Path) -> None:
    path = tmp_path / "data.bin"
    path.write_bytes(DATA)
    puts: list[bytes] = []
    initiated: list[dict[str, object]] = []

    with _client(puts, initiated) as client:
        upload_bytes(client, path, hash_=sha256_hex(DATA), content_type="application/octet-stream")

    assert initiated[0]["size_bytes"] == len(DATA)
    assert puts == [DATA[0:8], DATA[8:16], DATA[16:20]]


def test_a_file_that_shrinks_mid_upload_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "data.bin"
    path.write_bytes(DATA)
    puts: list[bytes] = []

    with (
        _client(puts, [], after_put=lambda: path.write_bytes(DATA[:10])) as client,
        pytest.raises(BookshelfError, match="shrank"),
    ):
        upload_bytes(client, path, hash_=sha256_hex(DATA), content_type="application/octet-stream")
    assert puts == [DATA[0:8]]


def test_a_replay_never_reads_a_whole_resource(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = Bundle(tmp_path / "bundle")
    bundle.set_book(
        BundleBook(volume="example", version="v1.0.0", visibility="public", license="MIT")
    )
    bundle.add_resource(data=DATA, hash_=sha256_hex(DATA), type_="tabular", name="data")
    bundle.add_book_entry(name="data")
    bundle.mark_book_published()
    bundle.write()

    def refuse(*_args: object) -> bytes:
        raise AssertionError("read the whole resource")

    monkeypatch.setattr(Bundle, "resource_bytes", refuse)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    recorded: list[httpx.Request] = []
    with replay_client(recorded) as client:
        replay_bundle(bundle, client)
