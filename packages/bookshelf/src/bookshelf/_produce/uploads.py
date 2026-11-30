"""Put already-serialised bytes into managed storage, returning the key they landed at.

The registration surface and the bundle replay both upload before they describe,
so the two-call upload dance lives here rather than in either of them.
"""

import threading
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from bookshelf._core.client import BookshelfClient
from bookshelf._core.errors import BookshelfError
from bookshelf._generated import models

# Each worker holds one upload part in memory, so this bounds memory as well as connections.
DEFAULT_UPLOAD_WORKERS = 4


def _part_complete(part: models.UploadPartInfo, etag: str | None) -> models.UploadPartComplete:
    if not etag:
        raise BookshelfError(f"presigned PUT for part {part.part_number} returned no ETag")
    return models.UploadPartComplete(part_number=part.part_number, etag=etag.strip('"'))


@contextmanager
def _range_reader(data: bytes | Path) -> Iterator[Callable[[int, int], bytes]]:
    """Yield a reader of ``[start, end)`` from ``data``, opening a file once for all its parts."""
    if isinstance(data, bytes):
        yield lambda start, end: data[start:end]
        return
    # Unbuffered, so a part is read from the file now rather than from bytes read ahead earlier.
    with data.open("rb", buffering=0) as handle:

        def read(start: int, end: int) -> bytes:
            handle.seek(start)
            chunk = bytearray()
            while len(chunk) < end - start:
                piece = handle.read(end - start - len(chunk))
                if not piece:
                    raise BookshelfError(f"{data} shrank while it was uploading")
                chunk += piece
            return bytes(chunk)

        yield read


def upload_bytes(
    client: BookshelfClient,
    data: bytes | Path,
    *,
    hash_: str,
    content_type: str,
    preview_id: UUID | None = None,
) -> str:
    """Upload ``data`` and return its managed storage path.

    A path is read one part at a time, so a large file is never held in memory whole.

    A deployment that already holds the content answers the initiate call with the key,
    so nothing is transferred for it.
    ``preview_id`` uploads under that preview's own prefix instead of the catalogue's.
    """
    request = models.IngestUploadInitiateRequest(
        hash=hash_,
        size_bytes=data.stat().st_size if isinstance(data, Path) else len(data),
        content_type=content_type,
    )
    plan = (
        client.initiate_ingest_upload(request)
        if preview_id is None
        else client.initiate_preview_upload(
            preview_id, models.PreviewUploadInitiateRequest(**request.model_dump())
        )
    )
    if isinstance(plan, models.UploadAlreadyExistsResponse):
        return plan.storage_path
    multipart = plan.upload_id != "single"
    completed: list[models.UploadPartComplete] = []
    with _range_reader(data) as read:
        for part in plan.parts:
            etag = client.put_presigned(
                part.presigned_url,
                read(part.start_byte, part.end_byte),
                content_type=content_type,
            )
            if multipart:
                completed.append(_part_complete(part, etag))
    if preview_id is not None:
        client.complete_preview_upload(
            preview_id,
            models.PreviewUploadCompleteRequest(
                upload_id=plan.upload_id,
                storage_path=plan.storage_path,
                parts=completed,
            ),
        )
    elif multipart:
        client.complete_ingest_upload(
            models.IngestUploadCompleteRequest(
                upload_id=plan.upload_id,
                storage_path=plan.storage_path,
                parts=completed,
            )
        )
    return plan.storage_path


def run_uploads(uploads: Sequence[Callable[[], str]], *, workers: int) -> list[str]:
    """Run ``uploads`` on up to ``workers`` threads and return their storage paths in order.

    The first upload to fail is raised, and the uploads not yet started are skipped.
    """
    if workers < 1:
        raise ValueError(f"upload workers must be at least 1, got {workers}")
    stop = threading.Event()
    # Appended as each failure happens, so the first entry is the first failure.
    failures: list[BaseException] = []

    def guarded(upload: Callable[[], str]) -> str:
        if stop.is_set():
            return ""
        try:
            return upload()
        except BaseException as exc:
            failures.append(exc)
            stop.set()
            raise

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="bookshelf-upload") as pool:
        futures = [pool.submit(guarded, upload) for upload in uploads]
        try:
            wait(futures, return_when=FIRST_EXCEPTION)
        finally:
            # After a failure or an interrupt, no queued upload should start.
            stop.set()
            pool.shutdown(cancel_futures=True)
        if failures:
            raise failures[0]
    return [future.result() for future in futures]


__all__ = ["DEFAULT_UPLOAD_WORKERS", "run_uploads", "upload_bytes"]
