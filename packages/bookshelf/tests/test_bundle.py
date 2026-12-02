"""Tests for the bundle contract, through the :class:`Bundle` interface."""

import importlib.metadata
import uuid
from pathlib import Path

import pytest

from bookshelf._core.errors import BookshelfError
from bookshelf._core.hashing import canonical_json_bytes, sha256_hex
from bookshelf.publisher.bundle import (
    BUNDLE_SCHEMA_VERSION,
    Bundle,
    BundleBook,
    InvalidBundleError,
    companion_filename,
    external_uri_problem,
    resource_filename,
    synthesise_pointer_hash,
)
from tests.conftest import BundleFactory


def test_a_recorded_published_book_validates(make_bundle: BundleFactory) -> None:
    bundle = make_bundle(entries=2)

    bundle.validate()

    assert bundle.require_framing().volume == "example"
    assert len(bundle.require_framing().entries) == 2


def test_a_bundle_with_no_book_framing_is_invalid(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "bundle")

    with pytest.raises(InvalidBundleError, match="no book framing"):
        bundle.validate()


def test_a_bundle_that_is_still_a_draft_is_invalid(make_bundle: BundleFactory) -> None:
    bundle = make_bundle(published=False)

    with pytest.raises(InvalidBundleError, match="does not record a publish operation"):
        bundle.validate()


def test_a_book_with_no_entries_is_invalid(make_bundle: BundleFactory) -> None:
    bundle = make_bundle(entries=0)

    with pytest.raises(InvalidBundleError, match="no book entries"):
        bundle.validate()


def test_an_entry_without_its_resource_is_invalid(make_bundle: BundleFactory) -> None:
    bundle = make_bundle()
    bundle.manifest.book.entries[0].name = "absent"  # type: ignore[union-attr]

    with pytest.raises(InvalidBundleError, match="book entry 'absent' has no resource"):
        bundle.validate()


def test_lineage_naming_an_unrecorded_resource_is_invalid(make_bundle: BundleFactory) -> None:
    """Replay resolves ``used`` against the same request, so an unrecorded name has no coordinate."""
    bundle = make_bundle()
    bundle.manifest.resources[0].used = ["absent"]

    with pytest.raises(InvalidBundleError, match="uses 'absent'"):
        bundle.validate()


def test_lineage_citing_a_digest_names_nothing_and_validates(make_bundle: BundleFactory) -> None:
    """An input the platform holds is cited by its bytes, so it names no resource here."""
    bundle = make_bundle()
    bundle.manifest.resources[0].used_digests = ["sha256:" + "b" * 64]

    bundle.validate()


def test_a_digest_ending_in_a_newline_is_not_canonical(make_bundle: BundleFactory) -> None:
    """``$`` alone would accept a trailing newline, which is not the digest it claims to be."""
    trailing = "sha256:" + "a" * 64 + "\n"

    with pytest.raises(ValueError, match="canonical"):
        resource_filename(trailing, "tabular")

    with pytest.raises(ValueError, match="canonical"):
        make_bundle().add_pointer(
            external_uri="https://example.invalid/raw.csv",
            hash_=trailing,
            type_="tabular",
            name="cited",
        )


def test_lineage_citing_a_non_canonical_digest_is_refused(make_bundle: BundleFactory) -> None:
    """Replay takes a canonical digest, so anything else fails as the record is written."""
    bundle = make_bundle()

    with pytest.raises(ValueError, match="canonical"):
        bundle.add_resource(
            data=b"derived",
            hash_=sha256_hex(b"derived"),
            type_="tabular",
            name="cited",
            generated=True,
            used_digests=["not-a-digest"],
        )


def test_lineage_citing_a_pinned_book_entry_validates(make_bundle: BundleFactory) -> None:
    """A book entry another build published is cited by coordinate, so it names no resource here."""
    bundle = make_bundle()
    coordinate = "bookshelf://primap-hist/v2.7_e002/by_country"

    record = bundle.add_resource(
        data=b"derived",
        hash_=sha256_hex(b"derived"),
        type_="tabular",
        name="cited",
        generated=True,
        used_entries=[coordinate],
    )

    bundle.write()

    assert record.used_entries == [coordinate]
    assert Bundle.read(bundle.root).manifest.resources[-1].used_entries == [coordinate]


@pytest.mark.parametrize(
    ("coordinate", "match"),
    [
        ("bookshelf://primap-hist/v2.7/by_country", "does not pin one entry"),
        ("bookshelf://primap-hist/v2.7_e002", "does not pin one entry"),
        ("bookshelf://sha256/" + "a" * 64, "by digest"),
        ("primap-hist/v2.7_e002/by_country", "starts with"),
    ],
)
def test_lineage_citing_an_unpinned_book_entry_is_refused(
    make_bundle: BundleFactory, coordinate: str, match: str
) -> None:
    """Replay cites the bytes the build read, so a coordinate that could name others is refused."""
    bundle = make_bundle()

    with pytest.raises(ValueError, match=match):
        bundle.add_resource(
            data=b"derived",
            hash_=sha256_hex(b"derived"),
            type_="tabular",
            name="cited",
            generated=True,
            used_entries=[coordinate],
        )


def test_lineage_recorded_after_its_consumer_is_invalid(make_bundle: BundleFactory) -> None:
    """An input registered after what consumes it does not exist yet when the server reads it."""
    bundle = make_bundle(entries=2)
    first, second = bundle.manifest.resources[0], bundle.manifest.resources[1]
    first.used = [second.name]

    with pytest.raises(InvalidBundleError, match="does not record before it"):
        bundle.validate()


def test_lineage_recorded_before_its_consumer_validates(make_bundle: BundleFactory) -> None:
    bundle = make_bundle(entries=2)
    first, second = bundle.manifest.resources[0], bundle.manifest.resources[1]
    second.used = [first.name]

    bundle.validate()


def test_managed_bytes_are_re_hashed_against_the_manifest(make_bundle: BundleFactory) -> None:
    """A bundle edited after recording must not publish content no reviewer saw."""
    bundle = make_bundle()
    resource = bundle.manifest.resources[0]
    (bundle.resources_dir / resource_filename(resource.hash, resource.type)).write_bytes(
        b"tampered"
    )

    with pytest.raises(InvalidBundleError) as raised:
        bundle.validate()

    assert f"resource {resource.name!r} has hash {resource.hash}, got sha256:" in str(raised.value)


def test_a_managed_resource_with_no_bytes_is_invalid(make_bundle: BundleFactory) -> None:
    """A manifest record whose byte file is gone is a refusal, not a crash."""
    bundle = make_bundle()
    resource = bundle.manifest.resources[0]
    (bundle.resources_dir / resource_filename(resource.hash, resource.type)).unlink()

    with pytest.raises(InvalidBundleError, match="has no bytes in the bundle"):
        bundle.validate()


def test_a_crafted_hash_is_invalid_rather_than_unreadable(make_bundle: BundleFactory) -> None:
    """A hash that names no byte file is a refusal, not an attempt to read a traversed path."""
    bundle = make_bundle()
    bundle.manifest.resources[0].hash = "sha256:../../etc/passwd"

    with pytest.raises(InvalidBundleError, match="non-canonical hash"):
        bundle.validate()


def test_a_pointer_is_not_re_hashed(tmp_path: Path) -> None:
    """A pointer has no byte file, so hashing one would fail on a valid bundle."""
    bundle = Bundle(tmp_path / "bundle")
    bundle.set_book(BundleBook(volume="example", version="v1.0.0"))
    bundle.add_pointer(
        external_uri="https://example.invalid/data.csv",
        hash_=synthesise_pointer_hash(
            type_="tabular", external_uri="https://example.invalid/data.csv"
        ),
        type_="tabular",
        name="entry-0",
    )
    bundle.add_book_entry(name="entry-0")
    bundle.mark_book_published()

    bundle.validate()


def test_require_framing_returns_the_recorded_book(make_bundle: BundleFactory) -> None:
    bundle = make_bundle()

    assert bundle.require_framing().version == "v1.0.0"


def test_require_framing_refuses_a_resources_only_bundle(tmp_path: Path) -> None:
    with pytest.raises(InvalidBundleError, match="no book framing"):
        Bundle(tmp_path / "bundle").require_framing()


def test_read_validated_returns_a_bundle_that_keeps_its_contract(
    make_bundle: BundleFactory,
) -> None:
    written = make_bundle(entries=2)

    loaded = Bundle.read_validated(written.root)

    assert len(loaded.manifest.resources) == 2


def test_read_validated_refuses_a_bundle_tampered_with_on_disk(
    make_bundle: BundleFactory,
) -> None:
    written = make_bundle()
    resource = written.manifest.resources[0]
    (written.resources_dir / resource_filename(resource.hash, resource.type)).write_bytes(
        b"tampered"
    )

    with pytest.raises(InvalidBundleError, match="has hash"):
        Bundle.read_validated(written.root)


def test_read_leaves_a_draft_loadable(make_bundle: BundleFactory) -> None:
    """Replay keeps the unvalidated read, because a bundle recorded as a draft replays as one."""
    written = make_bundle(published=False)

    loaded = Bundle.read(written.root)

    assert loaded.require_framing().published is False


def test_a_resource_name_round_trips(make_bundle: BundleFactory) -> None:
    written = make_bundle()

    reloaded = Bundle.read(written.root)

    assert reloaded.manifest.resources[0].name == "entry-0"


def test_an_invalid_bundle_is_a_bookshelf_error(make_bundle: BundleFactory) -> None:
    """One catch reaches every bundle refusal, so a caller never enumerates the rules."""
    bundle = make_bundle(published=False)

    with pytest.raises(BookshelfError):
        bundle.validate()


def test_a_written_bundle_records_the_pyarrow_that_wrote_its_bytes(
    make_bundle: BundleFactory,
) -> None:
    """Parquet is not stable across pyarrow versions, so the writer explains a hash change."""
    written = make_bundle()

    reloaded = Bundle.read(written.root)

    assert reloaded.manifest.writer is not None
    assert reloaded.manifest.writer.pyarrow == importlib.metadata.version("pyarrow")


_PINNED = uuid.UUID("26029217-b748-538f-afc6-20d34e032ffe")


def _read_manifest_text(tmp_path: Path, text: str) -> Bundle:
    """Write a hand-rolled manifest and read it back as a bundle."""
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "manifest.lock").write_text(text)
    return Bundle.read(root)


def test_a_manifest_with_no_writer_block_loads_with_writer_none(tmp_path: Path) -> None:
    """A bundle written before the header existed must still load."""
    loaded = _read_manifest_text(tmp_path, "schema_version: '3.0'\nresources: []\n")

    assert loaded.manifest.writer is None


def test_an_unknown_key_inside_writer_is_ignored(tmp_path: Path) -> None:
    """The header is additive, so a later client may record more than pyarrow."""
    loaded = _read_manifest_text(
        tmp_path,
        "schema_version: '3.1'\nresources: []\nwriter:\n  pyarrow: 1.2.3\n  polars: 9.9.9\n",
    )

    assert loaded.manifest.writer is not None
    assert loaded.manifest.writer.pyarrow == "1.2.3"


def test_a_manifest_declaring_an_older_major_is_refused(tmp_path: Path) -> None:
    """A v2 bundle keys its resources by tracking id, which this reader cannot name."""
    with pytest.raises(InvalidBundleError, match="keys its resources by tracking id"):
        _read_manifest_text(tmp_path, "schema_version: '2.0'\nresources: []\n")


def test_a_manifest_declaring_a_newer_major_is_refused(tmp_path: Path) -> None:
    """Reading it here would drop whatever the new major added meaning to."""
    with pytest.raises(InvalidBundleError, match="newer major"):
        _read_manifest_text(tmp_path, "schema_version: '4.0'\nresources: []\n")


@pytest.mark.parametrize(
    "text",
    [
        "schema_version: 3\nresources: []\n",
        "schema_version: 'three'\nresources: []\n",
        "- not a mapping\n",
        "[]\n",
        "false\n",
        "schema_version: '3.0'\nresources: [1]\n",
        "schema_version: '3.0'\nresources: [\n",
    ],
    ids=["numeric-version", "unparsable-version", "list", "empty-list", "false", "schema", "yaml"],
)
def test_an_unreadable_manifest_is_an_invalid_bundle(tmp_path: Path, text: str) -> None:
    with pytest.raises(InvalidBundleError):
        _read_manifest_text(tmp_path, text)


def test_a_newer_minor_still_loads(tmp_path: Path) -> None:
    """A minor is additive, so the models drop what they do not know and keep the rest."""
    loaded = _read_manifest_text(tmp_path, "schema_version: '3.11'\nresources: []\n")

    assert loaded.manifest.schema_version == "3.11"


def test_a_manifest_recording_dedupe_still_loads(tmp_path: Path) -> None:
    """A manifest from before 3.10 keeps its pin, and the retired field is dropped."""
    loaded = _read_manifest_text(
        tmp_path,
        "schema_version: '3.9'\n"
        "resources:\n"
        "- name: pinned\n"
        "  hash: sha256:" + "a" * 64 + "\n"
        "  type: tabular\n"
        "  dedupe: false\n"
        f"  tracking_id: {_PINNED}\n",
    )

    (resource,) = loaded.manifest.resources
    assert resource.tracking_id == _PINNED
    assert "dedupe" not in resource.model_dump()


@pytest.mark.parametrize(
    ("read", "written"),
    [("3.9", BUNDLE_SCHEMA_VERSION), (BUNDLE_SCHEMA_VERSION, BUNDLE_SCHEMA_VERSION)],
)
def test_writing_an_older_manifest_stamps_the_current_version(
    tmp_path: Path, read: str, written: str
) -> None:
    """A rewrite drops ``dedupe``, so it must not claim a version whose readers expect it."""
    loaded = _read_manifest_text(tmp_path, f"schema_version: '{read}'\nresources: []\n")

    loaded.write()

    assert Bundle.read(loaded.root).manifest.schema_version == written


def test_the_synthesised_pointer_hash_matches_the_backend_seed() -> None:
    """Pin the seed the backend hashes, because the two have to agree byte for byte.

    The backend computes this in ``_synthesise_hash``
    (``backend/src/bookshelf_api/services/registration.py``)
    over ``{type, sorted(locations)}``.
    Adding a field on either side changes the digest,
    and a pointer registered by the SDK then stops colliding with its canonical resource.
    """
    uri = "https://example.invalid/data.csv"
    seed = b'{"locations":[["external","https://example.invalid/data.csv"]],"type":"tabular"}'

    assert canonical_json_bytes({"type": "tabular", "locations": [["external", uri]]}) == seed
    assert synthesise_pointer_hash(type_="tabular", external_uri=uri) == (
        "sha256:7cf03fca2d1e24ee4c78e8d6f814e47b60ca5203a001e034bd2c8240e4a90bbe"
    )


def test_a_chart_pointer_hash_matches_the_platforms_vector() -> None:
    """The chart case of the platform's ``tests/data/pointer_hash_vectors.json``."""
    assert synthesise_pointer_hash(
        type_="chart", external_uri="https://example.com/charts/warming.json"
    ) == ("sha256:3e17e3ca0544e6fb3fbca0200870859d5bb4457020f656adcb5ac1a25a98d1cd")


def test_a_figure_is_stored_as_a_png() -> None:
    assert resource_filename("sha256:" + "a" * 64, "figure").endswith(".png")


def _add_public_figure(bundle: Bundle, alt_text: str | None) -> None:
    data = b"png"
    figure = bundle.add_resource(
        data=data, hash_=sha256_hex(data), type_="figure", name="fig", visibility="public"
    )
    figure.alt_text = alt_text
    bundle.add_book_entry(name="fig")


def test_a_public_figure_without_alt_text_is_invalid(make_bundle: BundleFactory) -> None:
    """The platform refuses one at replay, so a hand-edited manifest is refused before upload."""
    bundle = make_bundle()
    _add_public_figure(bundle, alt_text=None)

    with pytest.raises(
        InvalidBundleError, match="resource 'fig' is a public figure with no alt text"
    ):
        bundle.validate()


def test_alt_text_over_the_contract_limit_is_invalid(make_bundle: BundleFactory) -> None:
    """Replay would refuse it while building the request, so the manifest is refused first."""
    bundle = make_bundle()
    _add_public_figure(bundle, alt_text="a" * 1001)

    with pytest.raises(
        InvalidBundleError, match="1001 characters, and the platform accepts at most 1000"
    ):
        bundle.validate()


def test_a_public_figure_with_alt_text_validates(make_bundle: BundleFactory) -> None:
    bundle = make_bundle()
    _add_public_figure(bundle, alt_text="A bar chart.")

    bundle.validate()


def _add_figure_with_svg(bundle: Bundle, *, type_: str = "figure") -> tuple[Bundle, str]:
    data, svg = b"png", b"<svg/>"
    figure = bundle.add_resource(
        data=data, hash_=sha256_hex(data), type_=type_, name="fig", visibility="org", svg=svg
    )
    bundle.add_book_entry(name="fig")
    assert figure.svg_hash == sha256_hex(svg)
    return bundle, figure.svg_hash


def test_a_figure_with_an_svg_companion_validates_and_reads_back(
    make_bundle: BundleFactory,
) -> None:
    bundle, svg_hash = _add_figure_with_svg(make_bundle())

    bundle.validate()

    assert (bundle.resources_dir / companion_filename(svg_hash)).read_bytes() == b"<svg/>"
    assert bundle.svg_bytes(bundle.manifest.resources[-1]) == b"<svg/>"


def test_a_missing_svg_companion_is_invalid(make_bundle: BundleFactory) -> None:
    bundle, svg_hash = _add_figure_with_svg(make_bundle())
    (bundle.resources_dir / companion_filename(svg_hash)).unlink()

    with pytest.raises(InvalidBundleError, match="resource 'fig' has no svg companion bytes"):
        bundle.validate()


def test_a_tampered_svg_companion_is_invalid(make_bundle: BundleFactory) -> None:
    bundle, svg_hash = _add_figure_with_svg(make_bundle())
    (bundle.resources_dir / companion_filename(svg_hash)).write_bytes(b"tampered")

    with pytest.raises(InvalidBundleError, match="resource 'fig' has svg hash"):
        bundle.validate()


def test_an_svg_companion_on_a_tabular_resource_is_invalid(make_bundle: BundleFactory) -> None:
    bundle, _ = _add_figure_with_svg(make_bundle(), type_="tabular")

    with pytest.raises(InvalidBundleError, match="resource 'fig' is a tabular and records an svg"):
        bundle.validate()


def test_a_non_canonical_svg_hash_is_refused_when_read(tmp_path: Path) -> None:
    """The companion name comes from the hash, so a crafted one is refused before it names a path."""
    with pytest.raises(ValueError, match="canonical"):
        _read_manifest_text(
            tmp_path,
            "resources:\n"
            "- name: fig\n"
            "  hash: sha256:" + "a" * 64 + "\n"
            "  type: figure\n"
            "  svg_hash: ../../escape\n",
        )


def test_svg_bytes_refuses_a_record_without_a_companion(make_bundle: BundleFactory) -> None:
    bundle = make_bundle()

    with pytest.raises(ValueError, match="records no svg companion"):
        bundle.svg_bytes(bundle.manifest.resources[0])


def test_a_pin_needs_nothing_else(make_bundle: BundleFactory) -> None:
    """The server gives a pinned id its own row, so a lone pin validates."""
    written = make_bundle(entries=2)
    written.manifest.resources[0].tracking_id = _PINNED
    written.write()

    (resource, _) = Bundle.read_validated(written.root).manifest.resources
    assert resource.tracking_id == _PINNED


def test_a_hand_edited_pin_is_refused(make_bundle: BundleFactory) -> None:
    """A manifest edited on disk skips the recording checks, so validate repeats them."""
    written = make_bundle(entries=2)
    for resource in written.manifest.resources:
        resource.tracking_id = _PINNED
    written.write()

    with pytest.raises(InvalidBundleError, match="already pins"):
        Bundle.read_validated(written.root)


@pytest.mark.parametrize(
    "uri",
    ["rdm://slice/abc", "rdm://slice/cra-spei12/v1.3/spei12.ssp245", "rdm://dataset/spei12@2026.1"],
)
def test_a_pointer_name_may_hold_path_segments(uri: str) -> None:
    assert external_uri_problem(uri) is None


@pytest.mark.parametrize(
    "uri",
    [
        "rdm://slice/",
        "rdm://slice/..",
        "rdm://slice/a/../b",
        "rdm://slice/a/./b",
        "rdm://slice/a//b",
        "rdm://slice/a/b/",
        "rdm://slice//a",
        "rdm://slice/a/b@v1/c",
    ],
)
def test_a_pointer_name_with_an_empty_or_dot_segment_is_refused(uri: str) -> None:
    assert external_uri_problem(uri) is not None
