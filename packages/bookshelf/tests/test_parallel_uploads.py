"""Bundle uploads run on a bounded pool, and each resource keeps the key its own bytes landed at."""

import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from bookshelf._core.hashing import sha256_hex
from bookshelf._facade import Bookshelf
from bookshelf._produce.uploads import run_uploads
from bookshelf.publisher.bundle import Bundle, BundleBook
from bookshelf.publisher.replay import replay_bundle
from tests._replay import BASE_URL, replay_response

COUNT = 6


def _bundle(root: Path) -> Bundle:
    bundle = Bundle(root)
    bundle.set_book(
        BundleBook(volume="example", version="v1.0.0", visibility="public", license="MIT")
    )
    for i in range(COUNT):
        data = f"payload {i}".encode()
        bundle.add_resource(data=data, hash_=sha256_hex(data), type_="tabular", name=f"r{i}")
        bundle.add_book_entry(name=f"r{i}")
    bundle.mark_book_published()
    bundle.write()
    return bundle


def _client(replays: list[dict[str, object]], peak: list[int]) -> Bookshelf:
    """A deployment that holds every upload under a key named after its hash, and tracks concurrency."""
    lock = threading.Lock()
    active = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/bundles/replay":
            replays.append(json.loads(request.content))
            return httpx.Response(200, json=replay_response(resource_count=COUNT))
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        hash_ = json.loads(request.content)["hash"]
        return httpx.Response(200, json={"already_exists": True, "storage_path": f"ingest/{hash_}"})

    return Bookshelf(BASE_URL, auth=None, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("workers", [1, 3])
def test_uploads_stay_within_the_worker_limit(tmp_path: Path, workers: int) -> None:
    replays: list[dict[str, object]] = []
    peak = [0]

    with _client(replays, peak) as client:
        replay_bundle(_bundle(tmp_path / "bundle"), client, upload_workers=workers)

    assert peak[0] == workers
    resources = replays[0]["resources"]
    assert isinstance(resources, list)
    assert [r["storage_path"] for r in resources] == [f"ingest/{r['hash']}" for r in resources]


def test_zero_workers_is_refused() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        run_uploads([], workers=0)


def test_a_failed_upload_skips_the_ones_not_started() -> None:
    started: list[int] = []

    def upload(i: int) -> str:
        started.append(i)
        if i == 0:
            raise RuntimeError("upload failed")
        return str(i)

    uploads = [lambda i=i: upload(i) for i in range(10)]
    with pytest.raises(RuntimeError, match="upload failed"):
        run_uploads(uploads, workers=1)
    assert started == [0]


def test_the_first_failure_is_raised_even_behind_a_slower_one() -> None:
    """Upload 1 fails while upload 0 is still running, then upload 0 fails too."""
    started: list[int] = []
    one_failing = threading.Event()

    def upload(i: int) -> str:
        started.append(i)
        if i == 0:
            # The second worker runs upload 1 while this one blocks, so the order is fixed.
            assert one_failing.wait(timeout=5)
            time.sleep(0.05)
            raise RuntimeError("upload 0 failed")
        if i == 1:
            one_failing.set()
            raise RuntimeError("upload 1 failed")
        return str(i)

    uploads = [lambda i=i: upload(i) for i in range(20)]
    with pytest.raises(RuntimeError, match="upload 1 failed"):
        run_uploads(uploads, workers=2)
    assert sorted(started) == [0, 1]
