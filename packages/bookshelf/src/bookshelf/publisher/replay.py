"""Replay a recorded bundle through the platform's one-call replay endpoint.

``POST /v1/bundles/replay`` registers every resource,
mints the recorded activity's provenance edges,
drafts the book,
attaches every entry and publishes it,
all in one transaction that rolls back as a whole.
The client's job is therefore to put the managed bytes in place
and to project the manifest onto the request.

Every resource travels under its bundle-local name,
and so does every input the bundle carries.
An input the platform already holds travels under its digest,
which the server resolves against what the publishing organisation holds.
An entry of a published book travels under its pinned coordinate,
which the server resolves under the publisher's read access, in any organisation.
The server owns the name to tracking id mapping,
so nothing is carried between calls
and the manifest order is the contract:
an input is always registered before whatever consumes it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path

import httpx

from bookshelf._core.client import BookshelfClient
from bookshelf._core.errors import TransportError
from bookshelf._facade import Bookshelf
from bookshelf._generated import models
from bookshelf._produce.facade import discovery_input
from bookshelf._produce.serialise import SVG_CONTENT_TYPE, content_type_for
from bookshelf._produce.uploads import DEFAULT_UPLOAD_WORKERS, run_uploads, upload_bytes
from bookshelf.publisher.bundle import (
    Bundle,
    BundleActivity,
    BundleBook,
    BundleBookEntry,
    BundleResource,
    stated,
)
from bookshelf.publisher.reference import BookshelfReference


def _entry(entry: BundleBookEntry) -> models.ReplayEntry:
    """Project one recorded membership row. An omitted dictionary stays omitted, an empty one clears.

    A placement carries the tracking id of the resource it places.
    """
    placed = stated(tracking_id=entry.tracking_id)
    if entry.data_dictionary is None:
        return models.ReplayEntry(name=entry.name, **placed)
    return models.ReplayEntry(
        name=entry.name,
        data_dictionary=[
            models.DataDictionaryEntry.model_validate(item) for item in entry.data_dictionary
        ],
        **placed,
    )


def _activity(activity: BundleActivity) -> models.ReplayActivity:
    """Project the recorded activity, under the id it was recorded with.

    Sending the id again is what lets a repeated replay find the same activity
    rather than mint duplicate provenance edges.
    """
    return models.ReplayActivity(
        activity_id=activity.activity_id,
        kind=activity.kind,
        code_ref=activity.code_ref,
        config_hash=activity.config_hash,
        parameters=dict(activity.parameters),
        **stated(runner=activity.runner),
    )


def _book(book: BundleBook) -> models.ReplayBook:
    """Project the recorded framing, folding the editorial fields into discovery."""
    return models.ReplayBook(
        volume=book.volume,
        version=book.version,
        visibility=models.Visibility(book.visibility),
        entries=[_entry(entry) for entry in book.entries],
        published=book.published,
        **stated(
            metadata=book.metadata,
            discovery=discovery_input(
                book.discovery,
                description=book.description,
                license=book.license,
                authors=book.authors,
            ),
        ),
    )


def _used_entry(coordinate: str) -> models.ReplayUsedByEntry:
    """Project one cited book entry, which the manifest has already checked is pinned."""
    reference = BookshelfReference.parse(coordinate)
    return models.ReplayUsedByEntry(
        volume=reference.volume,
        version=reference.version,
        edition=reference.edition,
        name_in_book=reference.name_in_book,
    )


def _resource(
    resource: BundleResource,
    storage_path: str | None,
    svg_path: str | None = None,
) -> models.ReplayResource:
    """Project one recorded resource, addressing it and the inputs it carries by name.

    An input the platform already holds travels under its digest instead,
    because this request carries no resource for it to name.
    An entry of a published book travels under its pinned coordinate, after the digests.
    ``svg_path`` is the key the figure's svg companion was uploaded under,
    and a record without one sends no ``svg``.
    """
    pointer = resource.kind == "pointer"
    svg = None
    if resource.svg_hash is not None and svg_path is not None:
        svg = models.FigureSvgCompanion(storage_path=svg_path, hash=resource.svg_hash)
    return models.ReplayResource(
        name=resource.name,
        hash=resource.hash,
        type=models.ResourceType(resource.type),
        kind=models.ReplayResourceKind(resource.kind),
        visibility=models.Visibility(resource.visibility),
        metadata=dict(resource.metadata),
        generated=resource.generated,
        used=[
            *resource.used,
            *(models.ReplayUsedByHash(content_hash=digest) for digest in resource.used_digests),
            *(_used_entry(coordinate) for coordinate in resource.used_entries),
        ],
        **stated(
            format=resource.format,
            discovery=resource.discovery,
            size_bytes=None if pointer else resource.size,
            external_uri=resource.external_uri,
            storage_path=None if pointer else storage_path,
            svg=svg,
            role=None if resource.role is None else models.UsedRole(resource.role),
            tracking_id=resource.tracking_id,
        ),
    )


def _request(
    bundle: Bundle,
    storage_paths: Mapping[str, str],
    svg_paths: Mapping[str, str] | None = None,
) -> models.BundleReplayRequest:
    """Build the one request a replay sends, in the recorded resource order.

    ``storage_paths`` and ``svg_paths`` are the uploaded keys, by resource name.
    """
    manifest = bundle.manifest
    svg_paths = svg_paths or {}
    return models.BundleReplayRequest(
        resources=[
            _resource(resource, storage_paths.get(resource.name), svg_paths.get(resource.name))
            for resource in manifest.resources
        ],
        **stated(
            activity=None if manifest.activity is None else _activity(manifest.activity),
            book=None if manifest.book is None else _book(manifest.book),
        ),
    )


def _managed(bundle: Bundle) -> list[BundleResource]:
    """The recorded resources whose bytes the platform hosts."""
    return [resource for resource in bundle.manifest.resources if resource.kind == "managed"]


def _companions(bundle: Bundle) -> list[tuple[BundleResource, str]]:
    """Each managed resource carrying an svg companion, paired with the companion's hash."""
    return [
        (resource, resource.svg_hash)
        for resource in _managed(bundle)
        if resource.svg_hash is not None
    ]


def _upload(
    client: BookshelfClient, read: Callable[[], bytes], *, hash_: str, content_type: str
) -> str:
    """Read the bytes inside the worker, so only the files in flight are held in memory."""
    return upload_bytes(client, read(), hash_=hash_, content_type=content_type)


def send_bundle(
    client: BookshelfClient,
    bundle: Path | Bundle,
    *,
    upload_workers: int = DEFAULT_UPLOAD_WORKERS,
) -> models.BundleReplayResponse:
    """Apply the recipe's volume facts, then upload the managed bytes and send the bundle as one request.

    This is the seam the facade drives, so the transport stays behind it.
    The catalogue metadata and any plan are checked before the first upload,
    because a draft replays without :meth:`Bundle.validate`.
    Up to ``upload_workers`` files upload at once.
    """
    recorded = Bundle.read(bundle) if isinstance(bundle, Path) else bundle
    recorded.check_discovery()
    recorded.check_plans()
    book = recorded.manifest.book
    if book is not None and (update := book.volume_update) is not None:
        client.update_volume(book.volume, update)
    managed = _managed(recorded)
    companions = _companions(recorded)
    reads: list[tuple[Callable[[], bytes], str, str]] = [
        (partial(recorded.resource_bytes, resource), resource.hash, content_type_for(resource.type))
        for resource in managed
    ]
    reads += [
        (partial(recorded.svg_bytes, resource), svg_hash, SVG_CONTENT_TYPE)
        for resource, svg_hash in companions
    ]
    paths = run_uploads(
        [
            partial(_upload, client, read, hash_=hash_, content_type=content_type)
            for read, hash_, content_type in reads
        ],
        workers=upload_workers,
    )
    storage_paths = {
        resource.name: path for resource, path in zip(managed, paths[: len(managed)], strict=True)
    }
    svg_paths = {
        resource.name: path
        for (resource, _), path in zip(companions, paths[len(managed) :], strict=True)
    }
    try:
        return client.replay_bundle(_request(recorded, storage_paths, svg_paths))
    except TransportError as exc:
        if not isinstance(exc.__cause__, httpx.ReadTimeout):
            raise
        raise TransportError(
            f"{exc}. The server may still finish the replay, and replaying the bundle again converges on its edition"
        ) from exc


def replay_bundle(
    bundle: Path | Bundle,
    bs: Bookshelf,
    *,
    upload_workers: int = DEFAULT_UPLOAD_WORKERS,
) -> models.BundleReplayResponse:
    """Replay a recorded bundle through a Bookshelf client.

    Pass a :class:`pathlib.Path` for the usual publish workflow.
    The path must name a bundle directory containing its manifest and recorded resource bytes.
    Pass an already loaded :class:`Bundle`
    when the caller needs to inspect, validate, or transport the bundle before replay.

    The managed bytes are uploaded first,
    then the whole bundle is sent as one request.
    The server computes the seal from that request,
    so replaying the same bundle twice converges on one edition
    and the second run reports ``converged``.
    If the manifest marks the book as published, the same request publishes it.

    Args:
        bundle: Bundle directory or an already loaded bundle.
        bs: Open client used for the upload and the replay.
        upload_workers: Most files to upload at once, each held in memory while it uploads.

    Returns:
        What the replay resolved to, the resulting book among it.

    Raises:
        ValueError: The bundle contains an invalid resource representation.
    """
    return bs.replay_bundle(bundle, upload_workers=upload_workers)


__all__ = ["replay_bundle"]
