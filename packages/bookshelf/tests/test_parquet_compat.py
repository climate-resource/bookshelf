"""Parquet written under one pyarrow version reads back unchanged under another.

The committed files cover old writers read by the installed reader.
``BOOKSHELF_PARQUET_COMPAT_DIR`` adds files written elsewhere,
so the scheduled compatibility workflow can read a development writer's output with the oldest reader.
"""

import importlib.metadata
import os
import re
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from bookshelf._core.frames import ParquetScan, read_frame
from bookshelf._produce.serialise import serialise
from tests._parquet_compat import COMPAT_DIR, EXPECTED, compat_filename, plain, reference_frame

EXTRA_DIR = os.environ.get("BOOKSHELF_PARQUET_COMPAT_DIR")


def _compat_files() -> list[Path]:
    directories = [COMPAT_DIR, *([Path(EXTRA_DIR)] if EXTRA_DIR else [])]
    return sorted(path for directory in directories for path in directory.glob("*.parquet"))


COMPAT_FILES = pytest.mark.parametrize("path", _compat_files(), ids=lambda path: path.name)


def test_the_floor_and_a_recent_writer_are_committed() -> None:
    names = {path.name for path in COMPAT_DIR.glob("*.parquet")}

    assert compat_filename("18.0.0") in names
    assert len(names) >= 2


@pytest.mark.skipif(not EXTRA_DIR, reason="BOOKSHELF_PARQUET_COMPAT_DIR is not set")
def test_the_named_extra_directory_holds_parquet() -> None:
    """A missing artifact must fail the run rather than leave only the committed files tested."""
    assert EXTRA_DIR is not None
    assert list(Path(EXTRA_DIR).glob("*.parquet"))


@COMPAT_FILES
def test_a_whole_read_gives_back_the_reference_values(path: Path) -> None:
    assert plain(read_frame(path)) == EXPECTED


@COMPAT_FILES
def test_a_filtered_read_gives_back_the_matching_reference_rows(path: Path) -> None:
    columns = ["region", "year", "value", "count"]
    scan = ParquetScan(columns=columns, rows=pc.field("year") >= 2001)

    keep = [index for index, year in enumerate(EXPECTED["year"]) if year >= 2001]
    expected = {column: [EXPECTED[column][index] for index in keep] for column in columns}
    assert plain(read_frame(path, scan=lambda _schema: scan)) == expected


@COMPAT_FILES
def test_the_footer_names_the_writer_the_filename_records(path: Path) -> None:
    release = re.match(r"pyarrow-(\d+\.\d+\.\d+)", path.name)

    assert release is not None
    assert f"version {release.group(1)}" in pq.ParquetFile(path).metadata.created_by


def test_the_installed_writer_reproduces_its_committed_bytes() -> None:
    """The same pyarrow must give the same hash, whatever pandas or numpy built the frame."""
    committed = COMPAT_DIR / compat_filename(importlib.metadata.version("pyarrow"))
    if not committed.is_file():
        pytest.skip(f"no file is committed for this pyarrow: {committed.name}")

    assert serialise(reference_frame(), type="tabular").data == committed.read_bytes()
