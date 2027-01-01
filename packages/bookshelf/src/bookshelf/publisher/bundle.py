"""The bundle: an on-disk, replayable record of a run, using manifest schema v3.

A bundle holds a manifest and the content-addressed bytes of every managed resource,
so it is self-contained.
It can be produced, reviewed and validated with no server involved,
and replayed byte-for-byte when it is published.
It extends the ADR-0007 lock, and it is pre-edition:
the server assigns the edition during replay.

The bytes on disk are specified in ``docs/explanation/bundle-format.md``.
That document is the contract, and an implementation in another language is written against it.
This module implements it:

- :class:`Bundle` owns the directory, its ``resources/`` bytes, and the reads and writes over both.
- The ``Bundle*`` models mirror the manifest structure field for field.
  Each uses ``extra="ignore"``, which is the forward-compatibility contract.
  A manifest from a newer *minor* loads and keeps the fields this version models.
  :meth:`Bundle.read` refuses any other *major* rather than reinterpreting it.
- :meth:`Bundle.validate` asserts the rules that decide whether a bundle is a replayable
  published book, because the bundle already holds everything those rules need.
  It raises :class:`InvalidBundleError`,
  so every caller refuses the same bundles for the same reasons.

Serialisation is deterministic:
sorted keys,
LF newlines,
and no timestamps.
"""

from __future__ import annotations

import importlib.metadata
import ipaddress
import re
import socket
import stat
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic import ValidationError as PydanticValidationError

from bookshelf._core.errors import BookshelfError
from bookshelf._core.hashing import canonical_json_bytes, sha256_hex, sha256_path
from bookshelf._core.names import (
    RESOURCE_NAME_PATTERN,
    validate_book_version,
    validate_volume_name,
)
from bookshelf._generated import models
from bookshelf._produce import facade, helpers
from bookshelf._produce.provenance import canonical_config_hash, derive_activity_id
from bookshelf._produce.types import Role
from bookshelf.publisher.reference import BookshelfReference, InvalidReferenceError

BUNDLE_SCHEMA_VERSION = "3.12"

# A newer minor loads because the models ignore unknown fields, and any other major is refused:
# v2 keys resources by tracking id and v3 by name, which no rule maps without inventing names.
_SUPPORTED_SCHEMA_MAJOR = int(BUNDLE_SCHEMA_VERSION.split(".", 1)[0])

MANIFEST_NAME = "manifest.lock"
RESOURCES_DIRNAME = "resources"

# Map a resource ``type`` to the byte-file extension under ``resources/``.
# Mirrors ``serialise.py``: parquet for the frame types, png for a figure, opaque otherwise.
_EXTENSIONS = {"timeseries": "parquet", "tabular": "parquet", "figure": "png"}

# A canonical resource hash is ``sha256:`` + exactly 64 lowercase hex chars.
# Validate against this before deriving a byte-file name.
# The path component then remains a clean digest
# with no ``:``, ``/``, or ``.`` characters.
# A crafted manifest hash therefore cannot traverse out of ``resources/``.
_SHA256_RE = re.compile(r"^sha256:([0-9a-f]{64})$")

# Every writer of a manifest name goes through this,
# so a recorded bundle cannot carry a name the platform would refuse at replay.
ResourceName = Annotated[str, StringConstraints(pattern=RESOURCE_NAME_PATTERN.pattern)]


_REBUILD = "Run 'bookshelf record' to rebuild the bundle."


class RecordingError(BookshelfError, ValueError):
    """A build asked the recorder for something a bundle cannot hold."""


class InvalidBundleError(BookshelfError, ValueError):
    """A bundle on disk breaks the contract a bundle promises.

    The message names the invariant that failed
    and carries the detail a caller needs to render it.
    ``remedy`` is the sentence that tells the producer how to fix it.
    A caller therefore either holds a bundle that keeps its contract
    or holds an error explaining why it does not.
    """

    def __init__(self, message: str, *, remedy: str = _REBUILD) -> None:
        super().__init__(message)
        self.remedy = remedy


def _sha256_hex(hash_: str) -> str:
    """Return the 64-char hex digest of a canonical ``sha256:<hex>`` hash.

    Raises :class:`ValueError`
    unless the value is exactly ``sha256:``
    followed by 64 lowercase hex characters.
    The result is therefore safe to use as a filesystem path component.
    """
    # A full match, because ``$`` alone would let a trailing newline through.
    match = _SHA256_RE.fullmatch(hash_)
    if match is None:
        raise ValueError("hash must be canonical 'sha256:<64-lowercase-hex>'")
    return match.group(1)


# The shelf slug through which the backend funnels an ``external_uri``
# before synthesising a hash:
# ``LocationInput(shelf="external", path=external_uri)``.
_EXTERNAL_SHELF = "external"


def stated(**fields: Any) -> dict[str, Any]:
    """Keep only the fields a record states, so an omission never reaches the wire as a null.

    The replay request is serialised with ``exclude_unset``, so a field left out here is left out there.
    An empty list is an omission too, because the manifest defaults its list fields to one.
    """
    return {name: value for name, value in fields.items() if value is not None and value != []}


def synthesise_pointer_hash(
    *,
    type_: str,
    external_uri: str,
) -> str:
    """Synthesise the canonical hash of a hashless external pointer.

    Mirrors the backend's ``_synthesise_hash`` exactly.
    The digest is computed over ``{type, sorted(locations)}``,
    so the same external pointer collides on the same canonical resource
    no matter what the producer named it.
    The external URI is funnelled through the ``external`` shelf,
    so the bundle records the hash that the backend would assign
    to a hashless pointer.
    Replay always sends this recorded hash,
    so the two never diverge.
    """
    locations = [(_EXTERNAL_SHELF, external_uri)]
    seed = canonical_json_bytes(
        {
            "type": type_,
            "locations": locations,
        }
    )
    return sha256_hex(seed)


class BundleResource(BaseModel):
    """One resource recorded in the bundle manifest.

    ``name`` is the bundle-local name the resource is addressed by.
    It is unique within the manifest,
    every ``used`` reference and every book entry names a resource by it,
    and it is the name the platform registers the resource under.
    ``hash`` is the canonical pre-edition ``sha256:<hex>`` value.
    It drives replay registration idempotency.
    ``kind`` is the **explicit** discriminator between two variants:

    - ``"managed"``:
      the platform re-hosts the bytes.
      ``hash`` is the digest of the bytes at ``resources/<hex>.<ext>``.
      ``size`` is their length.
      For an activity output,
      ``generated`` marks the output,
      ``used`` names the resources recorded earlier that it was derived from,
      ``used_digests`` cites the inputs the platform already holds
      and this bundle records nothing for,
      and ``used_entries`` cites the published book entries it read, by pinned coordinate.
      ``role="plan"`` marks the plan the activity followed, such as a method card,
      which is neither generated nor derived from anything.
    - ``"pointer"``:
      an external pointer created with ``register_external``.
      ``external_uri`` is the target that the platform must not re-host.
      There is no byte file,
      and ``size`` is omitted.

    ``tags`` through ``alt_text`` are the catalogue metadata the resource itself carries.
    They are the resource's own and are never filled in from the book,
    so a book assembled from other people's data credits them on the thing they made.
    ``caption`` and ``alt_text`` are the words a figure carries,
    and a public figure must record an ``alt_text``.
    ``svg_hash`` is the digest of a figure's svg companion at ``resources/<hex>.svg``,
    which only a ``figure`` may record.
    ``tracking_id`` pins the id the platform registers the resource under,
    for a producer that already names its resources.

    ``extra="ignore"`` keeps each resource record forward-compatible,
    so an older reader still loads a record written by a later client
    by dropping the fields it does not model.
    """

    model_config = ConfigDict(extra="ignore")

    name: ResourceName
    hash: str  # canonical ``sha256:<hex>``
    type: str
    kind: Literal["managed", "pointer"] = "managed"
    format: str | None = None  # declared storage format, ``None`` when unknown
    visibility: Literal["hidden", "org", "public"] = "hidden"
    tags: list[str] = Field(default_factory=list)
    description: str | None = None
    authors: list[models.Author] | None = None
    doi: str | None = None
    citation: str | None = None
    license: str | None = None
    license_url: str | None = None
    caption: str | None = None
    alt_text: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    size: int | None = None  # byte length of a managed resource, ``None`` for a pointer
    external_uri: str | None = None  # the pointer target, ``None`` for a managed resource
    generated: bool = False
    used: list[ResourceName] = Field(default_factory=list)
    used_digests: list[str] = Field(default_factory=list)
    used_entries: list[str] = Field(default_factory=list)
    role: Role | None = None
    svg_hash: str | None = None  # canonical ``sha256:<hex>`` of the svg companion, figure only
    tracking_id: UUID | None = None

    @field_validator("used_digests")
    @classmethod
    def _digests_are_canonical(cls, value: list[str]) -> list[str]:
        """Refuse a digest replay would refuse, at the point it is recorded."""
        for digest in value:
            _sha256_hex(digest)
        return value

    @field_validator("used_entries")
    @classmethod
    def _entries_are_pinned(cls, value: list[str]) -> list[str]:
        """Refuse a coordinate that could name other bytes tomorrow, at the point it is recorded."""
        for uri in value:
            try:
                reference = BookshelfReference.parse(uri)
            except InvalidReferenceError as exc:
                raise ValueError(str(exc)) from exc
            if reference.edition is None or reference.name_in_book is None:
                raise ValueError(
                    f"{uri!r} does not pin one entry. "
                    "Write bookshelf://<volume>/<version>_e<edition>/<entry>"
                )
        return value

    @field_validator("svg_hash")
    @classmethod
    def _svg_hash_is_canonical(cls, value: str | None) -> str | None:
        """Refuse a companion hash that names no byte file, at the point it is recorded."""
        if value is not None:
            _sha256_hex(value)
        return value

    @property
    def discovery(self) -> models.ResourceDiscovery | None:
        """The catalogue metadata this record holds, nested as the wire carries it.

        A field the record never stated stays unset, so replay omits it rather than sending a null.
        ``None`` is a record that states nothing at all.
        """
        fields = stated(**self.model_dump(include=set(models.ResourceDiscovery.model_fields)))
        return models.ResourceDiscovery(**fields) if fields else None

    @model_validator(mode="after")
    def _a_pointer_records_its_target(self) -> BundleResource:
        """Hold the pointer invariant here, so a reader never has to re-derive it.

        A pointer exists to name bytes the platform must not re-host,
        so one without an ``external_uri`` names nothing and could never be replayed.
        """
        if self.kind == "pointer":
            if self.external_uri is None:
                raise ValueError("a pointer resource records the external_uri it points at")
            if self.size is not None:
                raise ValueError("a pointer resource carries no size, because it has no bytes")
        elif self.external_uri is not None:
            raise ValueError("a managed resource carries no external_uri")
        return self


class BundleActivity(BaseModel):
    """The activity envelope recorded in the bundle manifest.

    Mirrors the wire :class:`~bookshelf._generated.models.ActivityEnvelope`,
    minus build-level ``used`` references,
    which are recorded per resource.
    It contains the client-minted ``activity_id``
    and the descriptive fields.
    Replay creates the activity under this exact ``activity_id``.
    A repeated replay therefore finds the activity already present
    and mints no duplicate provenance edges.
    A recorded id is derived from the activity itself,
    so re-recording the same build writes the same manifest rather than a rival id.

    ``extra="ignore"`` tolerates fields added by a later client.
    """

    model_config = ConfigDict(extra="ignore")

    activity_id: UUID
    kind: str
    code_ref: str
    config_hash: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    runner: str | None = None


class BundleBookEntry(BaseModel):
    """One membership row in the book framing.

    ``name`` is a recorded resource's bundle-local name and the name it takes inside the book.
    An entry with a ``tracking_id`` is a placement instead, and ``name`` is its entry name alone.
    ``source`` is the ``bookshelf://`` reference a placement was reached through, when known.
    ``data_dictionary`` describes this entry's columns.
    ``None`` records omission so replay preserves an existing dictionary,
    while an empty list records an explicit clear.

    ``extra="ignore"`` tolerates fields added by a later client.
    """

    model_config = ConfigDict(extra="ignore")

    name: ResourceName
    data_dictionary: list[dict[str, Any]] | None = None
    tracking_id: UUID | None = None
    source: str | None = None

    @property
    def is_placement(self) -> bool:
        """Whether this entry places a resource the platform holds rather than a recorded one."""
        return self.tracking_id is not None


class BundleBook(BaseModel):
    """The book framing recorded in the bundle manifest (pre-edition).

    Mirrors the producer's
    ``create_draft_book -> attach_entry* -> publish`` arc.
    ``volume``, ``version``, ``visibility``, and ``license`` frame the draft.
    ``entries`` names the resources the book is made of.
    ``published`` records whether replay should publish the draft or leave it as a draft.
    ``authors`` and ``discovery`` carry the editorial framing the recipe resolved for this version,
    and replay sends both on the draft call so each book keeps its own copy of what was true when it was published.
    Publishing a later version therefore never rewrites what an earlier one says.

    ``discovery`` is keyed by the recipe's own field names.
    The API spells one of them differently,
    and that is reconciled where the replay request is built.

    ``volume_discovery`` holds the volume facts the recipe states, keyed as the wire keys them.
    Replay applies them to the volume before the book, and a fact the recipe leaves out keeps its value.

    The framing is **pre-edition** and has no ``edition`` field,
    as the server determines the edition depending on the content.

    ``extra="ignore"`` tolerates fields added by a later client.
    """

    model_config = ConfigDict(extra="ignore")

    volume: str
    version: str
    visibility: Literal["hidden", "org", "public"] = "hidden"
    license: str | None = None
    authors: list[dict[str, Any]] = Field(default_factory=list)
    discovery: dict[str, Any] | None = None
    description: str | None = None
    metadata: dict[str, Any] | None = None
    """The book's metadata blob, ``None`` when the build stated none so replay keeps the edition's."""
    entries: list[BundleBookEntry] = Field(default_factory=list)
    processing: list[tuple[str, str]] | None = None
    """The ``(code_ref, config_hash)`` pairs of the runs that generated this book's members.

    This is provenance, and it is not part of the seal.
    A rebuild whose code changed but whose data did not therefore converges on the existing edition.
    ``None`` means the recorder stated nothing.
    """
    published: bool = False
    volume_discovery: dict[str, Any] | None = None

    @property
    def discovery_input(self) -> models.BookDiscoveryInput | None:
        """The discovery profile replay sends, including the fields recorded separately."""
        return facade.discovery_input(
            self.discovery,
            description=self.description,
            license=self.license,
            authors=self.authors,
        )

    @property
    def volume_update(self) -> models.VolumeUpdate | None:
        """The patch replay sends to the volume, or ``None`` when the recipe states no volume facts."""
        if not self.volume_discovery:
            return None
        return models.VolumeUpdate(
            discovery=models.VolumeDiscoveryInput.model_validate(self.volume_discovery)
        )


def _pyarrow_version() -> str:
    """Return the installed pyarrow version, read from metadata because the import is slow."""
    return importlib.metadata.version("pyarrow")


class BundleWriter(BaseModel):
    """The library versions that produced the bytes under ``resources/``.

    Parquet output is not stable across pyarrow versions,
    so the same frame written by two pyarrow versions has two content hashes.
    Recording the writer version makes that difference explain itself,
    rather than surfacing as an unattributed change in the recorded hashes.

    ``extra="ignore"`` tolerates fields added by a later client.
    """

    model_config = ConfigDict(extra="ignore")

    pyarrow: str | None = None


class BundleManifest(BaseModel):
    """The bundle's ``manifest.lock`` document.

    Carries the schema version,
    the optional ``writer`` header,
    the optional ``activity`` envelope,
    the optional ``book`` framing,
    and the managed ``resources``.
    ``model_config`` uses ``extra="ignore"``.
    A manifest written by a later minor version therefore still loads,
    while fields this version does not model are dropped.
    This is the tracer's forward-compatibility contract.
    :meth:`Bundle.read` refuses a newer major before validation
    instead of reinterpreting it here.

    ``activity`` is ``None`` for a managed-only bundle.
    ``book`` is ``None`` for a resources-only bundle.
    Each extension is therefore additive.
    A bundle without them loads and replays
    exactly as it did before the extension landed.
    """

    # Tolerant of added fields:
    # later slices extend the manifest,
    # and an older reader must still load a newer bundle.
    model_config = ConfigDict(extra="ignore")

    schema_version: str = BUNDLE_SCHEMA_VERSION
    writer: BundleWriter | None = None
    activity: BundleActivity | None = None
    book: BundleBook | None = None
    resources: list[BundleResource] = Field(default_factory=list)


def _prepare_manifest(raw: dict[str, Any]) -> None:
    """Settle a raw manifest's schema version, ready for validation.

    A newer minor is forward-compatible.
    The models ignore unknown fields, so an additive change still loads.
    Any other major is refused rather than reinterpreted.
    A newer one could carry meaning this reader would silently drop.
    An older one keys its resources by tracking id,
    and reading it here would mean inventing the names the platform now addresses them by.
    """
    version = raw.get("schema_version", BUNDLE_SCHEMA_VERSION)
    if not isinstance(version, str):
        raise InvalidBundleError(f"bundle schema_version must be a string, got {version!r}")
    try:
        major = int(version.split(".", 1)[0])
    except ValueError as exc:
        raise InvalidBundleError(
            f"bundle schema_version {version!r} is not a valid version"
        ) from exc

    if major > _SUPPORTED_SCHEMA_MAJOR:
        raise InvalidBundleError(
            f"bundle schema_version {version!r} is a newer major than this client models "
            f"(schema {BUNDLE_SCHEMA_VERSION})",
            remedy="Upgrade bookshelf to read it.",
        )
    if major < _SUPPORTED_SCHEMA_MAJOR:
        raise InvalidBundleError(
            f"bundle schema_version {version!r} keys its resources by tracking id, "
            f"and this client addresses them by name (schema {BUNDLE_SCHEMA_VERSION})"
        )
    book = raw.get("book")
    if _older_than(version, (3, 12)) and isinstance(book, dict) and book.get("metadata") == {}:
        # A minor older than 3.12 wrote ``{}`` for metadata the build never stated.
        del book["metadata"]


def _describe(exc: PydanticValidationError) -> str:
    """Name each field the schema refused, on one line and without pydantic's documentation links."""
    return ", ".join(
        f"{'.'.join(str(part) for part in error['loc']) or 'manifest'}: {error['msg']}"
        for error in exc.errors(include_url=False)
    )


# Mirrors the platform: ``https`` to a public host, or a ``<scheme>://<form>/<name>[@<pin>]``
# pointer whose scheme the platform could never open.
_OPENABLE_SCHEMES = frozenset({"http", "https", "file", "s3"})
_POINTER_URI = re.compile(
    r"^(?P<scheme>[a-z][a-z0-9]*)://[a-z]+/"
    r"(?P<name>[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*)(?:@[A-Za-z0-9._~-]+)?$"
)


def external_uri_problem(uri: str) -> str | None:
    """Return why the platform would refuse ``uri`` as a pointer target, or ``None``."""
    if any(ord(char) < 0x20 for char in uri):
        return "contains control characters"
    try:
        parts = urlsplit(uri)
        host, _ = parts.hostname, parts.port
    except ValueError:
        return "is not a valid URL"
    scheme = parts.scheme.lower()
    if scheme != "https":
        pointer = _POINTER_URI.fullmatch(uri)
        if (
            pointer is None
            or pointer["scheme"] in _OPENABLE_SCHEMES
            or any(segment in {".", ".."} for segment in pointer["name"].split("/"))
        ):
            return "is neither an https URL nor a '<scheme>://<form>/<name>[@<pin>]' pointer"
        return None
    if not host:
        return "names no host"
    return _host_problem(host)


# A host whose last label is a number is an IPv4 address in one of the loose forms resolvers accept.
_NUMERIC_LABEL = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)")
_PRIVATE = "points at a private or reserved address"


def _host_problem(host: str) -> str | None:
    """Return why ``host`` is not a public host, judged offline, or ``None``.

    A DNS name that resolves to a private address is not caught, because that needs a lookup.
    """
    host = unicodedata.normalize("NFKC", host).replace("\u3002", ".").lower().rstrip(".")
    if not host or "%" in host:
        return "names no valid host"
    if host == "localhost" or host.endswith(".localhost"):
        return _PRIVATE
    try:
        address: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(host)
    except ValueError:
        if not _NUMERIC_LABEL.fullmatch(host.rsplit(".", 1)[-1]):
            return None
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return "names no valid host"
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return None if address.is_global else _PRIVATE


def _unknown_keys(raw: dict[str, Any]) -> list[str]:
    """Name every key in a raw manifest that the models would drop, as a path such as ``resources[0].x``."""
    found = _stray(raw, BundleManifest, "")
    for section, model in (("writer", BundleWriter), ("activity", BundleActivity)):
        found += _stray(raw.get(section), model, f"{section}.")
    book = raw.get("book")
    found += _stray(book, BundleBook, "book.")
    entries = book.get("entries") if isinstance(book, dict) else None
    for index, entry in enumerate(entries if isinstance(entries, list) else ()):
        found += _stray(entry, BundleBookEntry, f"book.entries[{index}].")
    older = _older_than(str(raw.get("schema_version", BUNDLE_SCHEMA_VERSION)), (3, 10))
    retired = _RETIRED_RESOURCE_KEYS if older else frozenset()
    resources = raw.get("resources")
    for index, resource in enumerate(resources if isinstance(resources, list) else ()):
        where = f"resources[{index}]."
        found += _stray(resource, BundleResource, where, retired=retired)
        authors = resource.get("authors") if isinstance(resource, dict) else None
        for position, author in enumerate(authors if isinstance(authors, list) else ()):
            found += _stray(author, models.Author, f"{where}authors[{position}].")
    return found


# Fields a minor older than 3.10 wrote, which a reader drops rather than refuses.
_RETIRED_RESOURCE_KEYS = frozenset({"dedupe"})


def _stray(
    raw: object, model: type[BaseModel], where: str, *, retired: frozenset[str] = frozenset()
) -> list[str]:
    if not isinstance(raw, dict):
        return []
    return [f"{where}{key}" for key in raw if key not in model.model_fields and key not in retired]


def _byte_filename(resource: BundleResource) -> str:
    """Return the byte-file name ``resource`` would have, refusing a hash that names none."""
    try:
        return resource_filename(resource.hash, resource.type)
    except ValueError as exc:
        raise InvalidBundleError(
            f"resource {resource.name!r} has a non-canonical hash {resource.hash!r}"
        ) from exc


def _version_key(version: str) -> tuple[int, ...]:
    """Order ``<major>.<minor>`` numerically, so 3.10 sorts after 3.9."""
    return tuple(int(part) for part in version.split("."))


def _older_than(version: str, minor: tuple[int, int]) -> bool:
    """Whether ``version`` is a valid version below ``minor``."""
    try:
        return _version_key(version) < minor
    except ValueError:
        return False


def resource_filename(hash_: str, type_: str) -> str:
    """Return the content-addressed byte-file name for ``hash_`` of ``type_``.

    Validates that ``hash_`` is a canonical ``sha256:<hex>``.
    Raises :class:`ValueError` otherwise.
    The result uses the bare 64-character digest
    plus a type-derived extension.
    ``resources/`` is therefore keyed purely on content,
    and a crafted hash cannot escape the directory.
    """
    hex_digest = _sha256_hex(hash_)
    return f"{hex_digest}.{_EXTENSIONS.get(type_, 'bin')}"


def companion_filename(hash_: str) -> str:
    """Return the byte-file name for a figure's svg companion with ``hash_``.

    Validates ``hash_`` the way :func:`resource_filename` does,
    so a crafted hash cannot escape ``resources/``.
    """
    return f"{_sha256_hex(hash_)}.svg"


def _dump_sorted_yaml(model: BaseModel) -> bytes:
    """Serialise a manifest model to deterministic YAML bytes (LF, UTF-8).

    Output is byte-identical across runs with unchanged inputs.
    It omits ``None`` values,
    sorts every mapping by key at every level,
    preserves list order,
    carries no timestamps,
    and never line-wraps.
    """
    text = yaml.dump(
        model.model_dump(mode="json", exclude_none=True),
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=True,
        width=10000,  # do not line-wrap long strings
    )
    # The manifest is LF regardless of the platform it was written on.
    normalised = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return normalised.encode("utf-8")


class Bundle:
    """A bundle directory on disk: the manifest plus ``resources/`` bytes.

    Construct one over a possibly empty directory.
    :meth:`add_resource` writes a content-addressed byte file
    and appends a manifest record.
    :meth:`write` flushes the manifest.
    :meth:`read` loads an existing bundle.

    A bundle also owns the rules that decide whether it is a replayable published book.
    :meth:`validate` asserts the whole contract,
    :meth:`require_framing` asserts the framing alone,
    and :meth:`read_validated` reads and asserts in one call.
    Each raises :class:`InvalidBundleError`,
    so a caller never has to rediscover a rule the bundle already knows.
    """

    def __init__(
        self,
        root: Path,
        manifest: BundleManifest | None = None,
        *,
        unknown_keys: Sequence[str] = (),
        from_disk: bool = False,
    ) -> None:
        self.root = root
        # What validate holds a manifest read from disk to, beyond what the models check.
        self.unknown_keys = tuple(unknown_keys)
        self.from_disk = from_disk
        # A fresh bundle records the writer versions of the machine writing it.
        # A manifest handed in came from disk, so it keeps whatever header it was written with.
        if manifest is None:
            manifest = BundleManifest(writer=BundleWriter(pyarrow=_pyarrow_version()))
        self.manifest = manifest

    @property
    def resources_dir(self) -> Path:
        """The ``resources/`` subdirectory holding content-addressed bytes."""
        return self.root / RESOURCES_DIRNAME

    @property
    def manifest_path(self) -> Path:
        """The path to ``manifest.lock`` within the bundle."""
        return self.root / MANIFEST_NAME

    def set_activity(self, activity: BundleActivity) -> None:
        """Record the activity envelope on the manifest (first call wins).

        A bundle represents one build.
        Recording a second envelope that differs in any field
        is therefore a programming error
        and raises :class:`ValueError`.
        Recording the *identical* envelope again is a no-op.
        """
        if self.manifest.activity is not None:
            if self.manifest.activity != activity:
                raise RecordingError("bundle already has a different activity recorded")
            return
        self.manifest.activity = activity

    def set_book(self, book: BundleBook) -> None:
        """Record the book framing on the manifest (one book per bundle).

        A bundle records one book's draft,
        attach,
        and publish arc.
        A second ``set_book`` therefore raises :class:`ValueError`.
        :meth:`add_book_entry` appends entries later.
        :meth:`mark_book_published` flips the publish flag.
        Both mutate the framing recorded here.
        """
        if self.manifest.book is not None:
            raise RecordingError("bundle already has a book recorded")
        self.manifest.book = book

    def add_used(self, resource_name: str, input_name: str) -> None:
        """Cite ``input_name`` as an input of the already recorded ``resource_name``, and of nothing else.

        The input must be recorded before the resource, as the replay contract requires.
        """
        position = {resource.name: index for index, resource in enumerate(self.manifest.resources)}
        if resource_name not in position:
            raise RecordingError(f"resource {resource_name!r} is not recorded in this bundle")
        if position.get(input_name, len(position)) >= position[resource_name]:
            raise RecordingError(
                f"resource {resource_name!r} cannot consume {input_name!r}, "
                "which this bundle does not record before it."
            )
        consumer = self.manifest.resources[position[resource_name]]
        if consumer.role == "plan":
            raise RecordingError(
                f"plan {resource_name!r} uses nothing, so it cannot consume {input_name!r}"
            )
        used = consumer.used
        if input_name not in used:
            used.append(input_name)

    def add_book_entry(
        self,
        *,
        name: str,
        data_dictionary: Sequence[models.DataDictionaryEntry] | None = None,
        tracking_id: UUID | None = None,
        source: str | None = None,
    ) -> BundleBookEntry:
        """Append the resource ``name`` to the recorded book's membership.

        ``name`` must be the bundle-local name of a resource
        already recorded in this manifest,
        and it is the name the entry takes inside the book.
        A ``tracking_id`` places a resource the platform already holds instead,
        so ``name`` is the entry's name alone and must not name a recorded resource.
        ``source`` is the reference the placed resource was reached through.
        ``data_dictionary`` belongs to this attachment rather than the book framing.
        Omit it to preserve an existing entry dictionary,
        or pass an empty sequence to clear one.
        The bundle therefore stays self-contained.
        A name attached twice, or a resource placed twice, raises :class:`ValueError` here
        instead of failing during replay,
        and so does an entry appended before the book is drafted.
        """
        if self.manifest.book is None:
            raise RecordingError("cannot attach a book entry before the book is drafted")
        entries = self.manifest.book.entries
        if any(entry.name == name for entry in entries):
            raise RecordingError(f"book entry name {name!r} already used in this book")
        entry = BundleBookEntry(
            name=name,
            data_dictionary=(
                None
                if data_dictionary is None
                else [item.model_dump(mode="json") for item in data_dictionary]
            ),
            tracking_id=tracking_id,
            source=source,
        )
        recorded = any(resource.name == name for resource in self.manifest.resources)
        if not entry.is_placement and not recorded:
            raise RecordingError(
                f"book entry {name!r} names a resource that is not recorded in this bundle"
            )
        if entry.is_placement and recorded:
            raise RecordingError(
                f"cannot place {tracking_id} as {name!r}, "
                "because this bundle records a resource of that name. "
                "Place it under a name the bundle does not record."
            )
        if entry.is_placement and any(other.tracking_id == tracking_id for other in entries):
            raise RecordingError(f"resource {tracking_id} is already placed in this book")
        self.manifest.book.entries.append(entry)
        return entry

    def mark_book_published(self) -> None:
        """Mark the recorded book to be **published** on replay.

        Without this, replay drafts and attaches but leaves the book a draft.
        Raises :class:`ValueError` if no book has been drafted yet.
        """
        if self.manifest.book is None:
            raise RecordingError("cannot publish before the book is drafted")
        self.manifest.book.published = True

    def add_resource(
        self,
        *,
        data: bytes,
        hash_: str,
        type_: str,
        name: str,
        format_: str | None = None,
        visibility: str = "hidden",
        discovery: models.ResourceDiscovery | None = None,
        metadata: dict[str, Any] | None = None,
        generated: bool = False,
        used: list[str] | None = None,
        used_digests: list[str] | None = None,
        used_entries: list[str] | None = None,
        svg: bytes | None = None,
        role: Role | None = None,
        tracking_id: UUID | None = None,
    ) -> BundleResource:
        """Write ``data`` to ``resources/<hex>`` and append a manifest record.

        The byte file is named from the content-addressed ``hash_``.
        Recording the same bytes twice is therefore a no-op write.
        Returns the appended :class:`BundleResource`.

        ``generated`` and ``used`` carry lineage
        when the resource was produced inside an activity.
        ``generated`` marks it as an activity output.
        ``used`` names the resources it was derived from,
        each of which must already be recorded.
        ``used_digests`` cites the inputs the platform already holds,
        which this bundle records nothing for and so has no name for.
        ``used_entries`` cites the published book entries it read, each by its pinned coordinate.
        ``role="plan"`` records the activity's plan instead, which is neither generated nor uses anything.
        All default to the no-lineage case,
        so a plain managed registration retains its earlier shape.
        ``svg`` is a figure's vector companion.
        It is written to ``resources/<hex>.svg`` under its own digest,
        which the record carries as ``svg_hash``.

        ``hash_`` must be the canonical ``sha256:<hex>`` of ``data``.
        The digest is recomputed and verified before any write.
        A mismatch raises :class:`ValueError`.
        The content-addressed name therefore always matches the bytes.
        The happy path already has this property
        because the hash comes from the shared serialiser.
        The check is defence in depth against a forged hash.
        """
        expected = sha256_hex(data)
        if hash_ != expected:
            raise RecordingError(f"hash {hash_!r} does not match bytes (expected {expected!r})")
        self.resources_dir.mkdir(parents=True, exist_ok=True)
        byte_path = self.resources_dir / resource_filename(hash_, type_)
        byte_path.write_bytes(data)
        svg_hash = None
        if svg is not None:
            svg_hash = sha256_hex(svg)
            (self.resources_dir / companion_filename(svg_hash)).write_bytes(svg)
        return self._append(
            hash_=hash_,
            type_=type_,
            kind="managed",
            name=name,
            format_=format_,
            visibility=visibility,
            discovery=discovery,
            metadata=metadata,
            size=len(data),
            generated=generated,
            used=used,
            used_digests=used_digests,
            used_entries=used_entries,
            svg_hash=svg_hash,
            role=role,
            tracking_id=tracking_id,
        )

    def add_pointer(
        self,
        *,
        external_uri: str,
        hash_: str,
        type_: str,
        name: str,
        visibility: str = "hidden",
        discovery: models.ResourceDiscovery | None = None,
        metadata: dict[str, Any] | None = None,
        generated: bool = False,
        used: list[str] | None = None,
        used_digests: list[str] | None = None,
        used_entries: list[str] | None = None,
        tracking_id: UUID | None = None,
    ) -> BundleResource:
        """Append a ``kind="pointer"`` manifest record: write **no** bytes.

        The platform must not re-host an external pointer.
        There is therefore no content-addressed byte file.
        The record carries ``external_uri``
        and the canonical ``hash`` used by replay.
        ``hash_`` is validated as a canonical ``sha256:<hex>``,
        which is the same shape as a managed hash.
        Invalid values raise :class:`ValueError`.
        Returns the appended :class:`BundleResource`.
        """
        _sha256_hex(hash_)  # validate canonical shape. Pointers carry no byte file
        problem = external_uri_problem(external_uri)
        if problem is not None:
            raise RecordingError(
                f"pointer {name!r} target {external_uri!r} {problem}, so the platform would refuse it. "
                "Point at a public https URL instead"
            )
        return self._append(
            hash_=hash_,
            type_=type_,
            kind="pointer",
            name=name,
            visibility=visibility,
            discovery=discovery,
            metadata=metadata,
            external_uri=external_uri,
            generated=generated,
            used=used,
            used_digests=used_digests,
            used_entries=used_entries,
            tracking_id=tracking_id,
        )

    def _append(
        self,
        *,
        hash_: str,
        type_: str,
        kind: Literal["managed", "pointer"],
        name: str,
        visibility: str,
        discovery: models.ResourceDiscovery | None,
        metadata: dict[str, Any] | None,
        generated: bool,
        used: list[str] | None,
        used_digests: list[str] | None,
        used_entries: list[str] | None,
        format_: str | None = None,
        size: int | None = None,
        external_uri: str | None = None,
        svg_hash: str | None = None,
        role: Role | None = None,
        tracking_id: UUID | None = None,
    ) -> BundleResource:
        """Build one manifest record and append it, so both variants share one shape.

        ``size``, ``format_`` and ``svg_hash`` stay unset for a pointer,
        and ``external_uri`` stays unset for a managed resource.
        The name and the ordering rules the replay contract states are asserted here,
        so a bundle that could not be replayed is refused as it is recorded.
        """
        if role == "plan" and (generated or used or used_digests or used_entries):
            raise RecordingError(f"plan {name!r} is not generated by the activity and uses nothing")
        recorded = {resource.name for resource in self.manifest.resources}
        if name in recorded:
            raise RecordingError(f"resource name {name!r} is already recorded in this bundle")
        if tracking_id is not None and any(
            resource.tracking_id == tracking_id for resource in self.manifest.resources
        ):
            raise RecordingError(f"tracking id {tracking_id} is already recorded in this bundle")
        placed = self.manifest.book.entries if self.manifest.book is not None else ()
        if any(entry.is_placement and entry.name == name for entry in placed):
            raise RecordingError(f"resource name {name!r} is already a placed entry of this book")
        for reference in used or ():
            if reference not in recorded:
                raise RecordingError(
                    f"resource {name!r} consumes {reference!r}, "
                    "which this bundle does not record before it. "
                    "Inputs must be registered before whatever consumes them."
                )
        record = BundleResource(
            name=name,
            hash=hash_,
            type=type_,
            kind=kind,
            format=format_,
            visibility=visibility,
            # The wire model unwraps its own constrained scalars, and an unset field
            # falls through to the record's default rather than arriving as a null.
            **(discovery or models.ResourceDiscovery()).model_dump(exclude_none=True),
            metadata=dict(metadata or {}),
            size=size,
            external_uri=external_uri,
            generated=generated,
            used=list(used or []),
            used_digests=list(used_digests or []),
            used_entries=list(used_entries or []),
            svg_hash=svg_hash,
            role=role,
            tracking_id=tracking_id,
        )
        self.manifest.resources.append(record)
        return record

    def _contained(self, filename: str) -> Path:
        """Return the resolved path of ``filename`` under ``resources/``, refusing one outside the bundle.

        The hash alone cannot catch a byte file swapped for a symlink to identical bytes elsewhere.
        """
        path = self.resources_dir / filename
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root.resolve()):
            raise InvalidBundleError(f"{path} resolves to {resolved}, outside the bundle")
        return resolved

    def resource_path(self, record: BundleResource) -> Path:
        """Return the path of the recorded bytes for ``record`` under ``resources/``.

        Routes through :func:`resource_filename`.
        A non-canonical ``hash`` in a crafted manifest
        therefore raises :class:`ValueError`
        instead of naming a traversed path outside ``resources/``,
        and a byte file that resolves outside the bundle raises :class:`InvalidBundleError`.
        """
        return self._contained(resource_filename(record.hash, record.type))

    def resource_bytes(self, record: BundleResource) -> bytes:
        """Read back the recorded bytes for ``record``, guarded as :meth:`resource_path` is."""
        return self.resource_path(record).read_bytes()

    def svg_path(self, record: BundleResource) -> Path:
        """Return the path of the svg companion for ``record`` under ``resources/``.

        Raises :class:`ValueError` when the record carries no ``svg_hash``,
        and routes through :func:`companion_filename` for the same traversal guard
        :meth:`resource_path` has.
        """
        if record.svg_hash is None:
            raise ValueError(f"resource {record.name!r} records no svg companion")
        return self._contained(companion_filename(record.svg_hash))

    def svg_bytes(self, record: BundleResource) -> bytes:
        """Read back the svg companion for ``record``, guarded as :meth:`svg_path` is."""
        return self.svg_path(record).read_bytes()

    def require_framing(self) -> BundleBook:
        """Return the recorded book framing, or raise :class:`InvalidBundleError`.

        A resources-only bundle records no book,
        so replay has nothing to draft.
        """
        if self.manifest.book is None:
            raise InvalidBundleError("bundle has no book framing")
        return self.manifest.book

    def validate(self) -> None:
        """Assert this bundle is a replayable published book.

        The contract is:

        - a manifest read from disk holds no key its schema lacks, unless a newer minor wrote it
        - the bundle records a book framing
        - that book is marked for publication
        - the book has at least one entry
        - the volume and version are labels the platform can address
        - every resource name is unique, and so is every entry name
        - every entry names a resource recorded in the same manifest,
          except a placement, whose name must not name one
        - no resource is placed twice, because the platform refuses a repeated placement
        - every pinned ``tracking_id`` is unique
        - every ``used`` name is recorded earlier in the manifest than what consumes it
        - a manifest read from disk states the book's ``processing``, and it matches the activity, and the activity's ``config_hash``
          is the digest of its parameters unless its ``activity_id`` is the one derived from them
        - every public figure records a nonblank ``alt_text``, because the platform refuses one without
        - the volume, book and resource catalogue metadata meet the platform's contract,
          so a citation, caption or alt text over its limit is refused before any upload
        - every pointer names a target the platform accepts, and has no bytes in the bundle
        - every managed resource records a ``size``, and its bytes are a regular file inside the bundle,
          are as long as the recorded ``size``, and still hash to the recorded hash,
          which a non-canonical hash cannot satisfy because it names no byte file
        - every recorded ``svg_hash`` sits on a ``figure`` and names companion bytes that still hash to it

        The bytes are re-hashed rather than trusted,
        so a bundle edited between record and replay is refused here
        instead of publishing content that no reviewer saw.
        Raises :class:`InvalidBundleError` naming the first invariant that fails.
        """
        self._check_known_keys()
        framing = self.require_framing()
        if not framing.published:
            raise InvalidBundleError("bundle does not record a publish operation")
        if not framing.entries:
            raise InvalidBundleError("bundle has no book entries")
        try:
            validate_volume_name(framing.volume)
            validate_book_version(framing.version)
        except ValueError as exc:
            raise InvalidBundleError(str(exc)) from exc

        recorded: set[str] = set()
        for resource in self.manifest.resources:
            if resource.name in recorded:
                raise InvalidBundleError(f"resource name {resource.name!r} is recorded twice")
            recorded.add(resource.name)

        placed: set[UUID] = set()
        for entry in framing.entries:
            if entry.tracking_id is None:
                if entry.name not in recorded:
                    raise InvalidBundleError(f"book entry {entry.name!r} has no resource")
                continue
            if entry.name in recorded:
                raise InvalidBundleError(
                    f"book entry {entry.name!r} places {entry.tracking_id}, "
                    "but the bundle records a resource of that name"
                )
            if entry.tracking_id in placed:
                raise InvalidBundleError(
                    f"book entry {entry.name!r} places {entry.tracking_id}, "
                    "which another entry already places"
                )
            placed.add(entry.tracking_id)
        named: set[str] = set()
        for entry in framing.entries:
            if entry.name in named:
                raise InvalidBundleError(f"book entry {entry.name!r} appears twice in the book")
            named.add(entry.name)

        pinned: set[UUID] = set()
        for resource in self.manifest.resources:
            if resource.tracking_id is None:
                continue
            if resource.tracking_id in pinned:
                raise InvalidBundleError(
                    f"resource {resource.name!r} pins {resource.tracking_id}, "
                    "which another resource already pins"
                )
            pinned.add(resource.tracking_id)

        # Replay resolves lineage against the resources of the same request,
        # so an input that lands later than its consumer has nothing to resolve to.
        seen: set[str] = set()
        for resource in self.manifest.resources:
            for used in resource.used:
                if used not in seen:
                    raise InvalidBundleError(
                        f"resource {resource.name!r} uses {used!r}, "
                        "which the manifest does not record before it"
                    )
            seen.add(resource.name)

        self._check_activity(framing)
        self.check_discovery()
        self.check_plans()

        managed_hashes = {
            resource.hash for resource in self.manifest.resources if resource.kind == "managed"
        }
        for resource in self.manifest.resources:
            if resource.kind == "pointer":
                self._check_pointer(resource, managed_hashes)
                continue
            self._check_managed(resource)
            self._check_svg(resource)

    def _check_activity(self, framing: BundleBook) -> None:
        """Refuse an activity envelope, or a processing record, edited after recording."""
        activity = self.manifest.activity
        expected = [] if activity is None else [(activity.code_ref, activity.config_hash)]
        if framing.processing is None and self.from_disk:
            raise InvalidBundleError(
                "book records no processing, which every written bundle states"
            )
        if framing.processing is not None and list(framing.processing) != expected:
            raise InvalidBundleError(
                f"book processing {[list(pair) for pair in framing.processing]} "
                f"does not match the activity that generated its members {[list(pair) for pair in expected]}"
            )
        if activity is None:
            return
        # A producer may record a better digest than the parameters', or name its own activity,
        # but a hash and an id that both disagree with the parameters mean the envelope was edited.
        derived_id = derive_activity_id(
            kind=activity.kind,
            code_ref=activity.code_ref,
            config_hash=activity.config_hash,
            parameters=activity.parameters,
        )
        if (
            activity.config_hash != canonical_config_hash(activity.parameters)
            and activity.activity_id != derived_id
        ):
            raise InvalidBundleError(
                f"activity config_hash {activity.config_hash} is not the digest of its parameters, "
                f"and activity_id {activity.activity_id} is not derived from them"
            )

    def _check_pointer(self, resource: BundleResource, managed_hashes: set[str]) -> None:
        """Refuse a pointer the platform would refuse, or one that was a managed resource."""
        problem = external_uri_problem(resource.external_uri or "")
        if problem is not None:
            raise InvalidBundleError(
                f"pointer {resource.name!r} target {resource.external_uri!r} {problem}"
            )
        if resource.hash in managed_hashes:
            return
        filename = _byte_filename(resource)
        if (self.resources_dir / filename).exists():
            raise InvalidBundleError(
                f"pointer {resource.name!r} has bytes in the bundle at {RESOURCES_DIRNAME}/{filename}, "
                "so it was recorded as a managed resource"
            )

    def _check_managed(self, resource: BundleResource) -> None:
        """Refuse managed bytes that are missing, outside the bundle, or not what the manifest says."""
        if resource.size is None:
            raise InvalidBundleError(f"resource {resource.name!r} records no size")
        path = self._regular(_byte_filename(resource), resource)
        try:
            size = path.stat().st_size
            actual = sha256_path(path)
        except OSError as exc:
            raise InvalidBundleError(
                f"resource {resource.name!r} has no bytes in the bundle: {exc}"
            ) from exc
        if actual != resource.hash:
            raise InvalidBundleError(
                f"resource {resource.name!r} has hash {resource.hash}, got {actual}"
            )
        if resource.size != size:
            raise InvalidBundleError(
                f"resource {resource.name!r} records size {resource.size}, but its bytes are {size}"
            )

    def _regular(self, filename: str, resource: BundleResource) -> Path:
        """Return the contained path of ``filename``, refusing one that reading would block on."""
        path = self._contained(filename)
        if path.exists() and not stat.S_ISREG(path.stat().st_mode):
            raise InvalidBundleError(
                f"resource {resource.name!r} bytes at {RESOURCES_DIRNAME}/{filename} are not a regular file"
            )
        return path

    def _check_known_keys(self) -> None:
        """Refuse a key this schema does not model, unless a newer minor wrote it."""
        if not self.unknown_keys:
            return
        try:
            newer = _version_key(self.manifest.schema_version) > _version_key(BUNDLE_SCHEMA_VERSION)
        except ValueError:
            newer = False
        if not newer:
            raise InvalidBundleError(
                f"{MANIFEST_NAME} records {self.unknown_keys[0]}, "
                f"which schema {self.manifest.schema_version} does not have"
            )

    def _check_svg(self, resource: BundleResource) -> None:
        """Refuse a companion the platform would refuse, before any bytes upload."""
        if resource.svg_hash is None:
            return
        if resource.type != "figure":
            raise InvalidBundleError(
                f"resource {resource.name!r} is a {resource.type} and records an svg companion, "
                "which only a figure may carry"
            )
        path = self._regular(companion_filename(resource.svg_hash), resource)
        try:
            actual = sha256_path(path)
        except OSError as exc:
            raise InvalidBundleError(
                f"resource {resource.name!r} has no svg companion bytes in the bundle: {exc}"
            ) from exc
        if actual != resource.svg_hash:
            raise InvalidBundleError(
                f"resource {resource.name!r} has svg hash {resource.svg_hash}, got {actual}"
            )

    def check_plans(self) -> None:
        """Refuse a plan the platform would refuse, before any bytes upload.

        A plan belongs to the recorded activity and is neither generated nor derived from anything.
        A loaded manifest may have been edited since it was recorded, so replay calls this on its own.
        """
        for resource in self.manifest.resources:
            if resource.role != "plan":
                continue
            if self.manifest.activity is None:
                raise InvalidBundleError(f"plan {resource.name!r} has no activity to belong to")
            if (
                resource.generated
                or resource.used
                or resource.used_digests
                or resource.used_entries
            ):
                raise InvalidBundleError(
                    f"plan {resource.name!r} is not generated by the activity and uses nothing"
                )

    def check_discovery(self) -> None:
        """Refuse catalogue metadata the platform would refuse, before any bytes upload.

        A draft or resources-only bundle replays without :meth:`validate`,
        so replay calls this on its own to keep a hand-edited manifest from uploading first.
        Raises :class:`InvalidBundleError` naming the volume, book or first resource that fails.
        """
        book = self.manifest.book
        if book is not None:
            try:
                _ = book.volume_update
            except PydanticValidationError as exc:
                error = exc.errors()[0]
                field = ".".join(str(part) for part in error["loc"]) or "volume_discovery"
                raise InvalidBundleError(
                    f"volume {book.volume!r} records {field}, which the contract refuses: {error['msg']}"
                ) from exc
            try:
                _ = book.discovery_input
            except PydanticValidationError as exc:
                raise InvalidBundleError(
                    f"book {book.version!r} in volume {book.volume!r} has invalid discovery metadata: "
                    f"{_describe(exc)}"
                ) from exc
        for resource in self.manifest.resources:
            words = resource.caption is not None or resource.alt_text is not None
            if resource.type == "figure" or words:
                try:
                    helpers.check_figure_facts(
                        resource.type,
                        models.Visibility(resource.visibility),
                        name=resource.name,
                        caption=resource.caption,
                        alt_text=resource.alt_text,
                    )
                except ValueError as exc:
                    raise InvalidBundleError(str(exc)) from exc
            try:
                _ = resource.discovery
            except PydanticValidationError as exc:
                error = exc.errors()[0]
                field = ".".join(str(part) for part in error["loc"]) or "discovery"
                raise InvalidBundleError(
                    f"resource {resource.name!r} records a {field} the contract refuses: "
                    f"{error['msg']}"
                ) from exc

    def write(self) -> None:
        """Flush the manifest to ``manifest.lock`` (deterministic YAML).

        An older manifest is written as the current version,
        because the models have already dropped fields its readers expect.
        """
        if _version_key(self.manifest.schema_version) < _version_key(BUNDLE_SCHEMA_VERSION):
            self.manifest.schema_version = BUNDLE_SCHEMA_VERSION
        manifest = self.manifest
        book, activity = manifest.book, manifest.activity
        if book is not None and book.processing is None:
            # Stated on disk only, so a later activity still decides it for the next write.
            stamped = [] if activity is None else [(activity.code_ref, activity.config_hash)]
            manifest = manifest.model_copy(
                update={"book": book.model_copy(update={"processing": stamped})}
            )
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_bytes(_dump_sorted_yaml(manifest))

    @classmethod
    def read(cls, root: Path) -> Bundle:
        """Load an existing bundle directory.

        Within the supported major, the manifest is parsed tolerantly with ``extra="ignore"``.
        A bundle written by a later minor therefore still loads
        and keeps only the fields this schema models.
        Any other major, or a manifest the schema rejects, raises :class:`InvalidBundleError`
        instead of being reinterpreted under the current semantics.

        The read is structural.
        A bundle recorded as a draft loads here and replays as a draft.
        """
        path = root / MANIFEST_NAME
        if path.exists() and not stat.S_ISREG(path.stat().st_mode):
            raise InvalidBundleError(f"{MANIFEST_NAME} is not a regular file")
        try:
            raw = yaml.safe_load(path.read_bytes())
        except yaml.YAMLError as exc:
            raise InvalidBundleError(f"{MANIFEST_NAME} is not valid YAML: {exc}") from exc
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise InvalidBundleError(f"{MANIFEST_NAME} must contain a YAML mapping")
        _prepare_manifest(raw)
        try:
            manifest = BundleManifest.model_validate(raw)
        except PydanticValidationError as exc:
            raise InvalidBundleError(
                f"{MANIFEST_NAME} does not match the bundle schema: {_describe(exc)}"
            ) from exc
        return cls(root=root, manifest=manifest, unknown_keys=_unknown_keys(raw), from_disk=True)

    @classmethod
    def read_validated(cls, root: Path) -> Bundle:
        """Load a bundle directory and assert its contract in one call.

        Raises whatever :meth:`read` raises for an unreadable manifest,
        and :class:`InvalidBundleError` for a bundle that is not a replayable published book.
        """
        bundle = cls.read(root)
        bundle.validate()
        return bundle


__all__ = [
    "BUNDLE_SCHEMA_VERSION",
    "MANIFEST_NAME",
    "RESOURCES_DIRNAME",
    "Bundle",
    "BundleActivity",
    "BundleBook",
    "BundleBookEntry",
    "BundleManifest",
    "BundleResource",
    "BundleWriter",
    "InvalidBundleError",
    "RecordingError",
    "companion_filename",
    "external_uri_problem",
    "resource_filename",
    "stated",
    "synthesise_pointer_hash",
]
