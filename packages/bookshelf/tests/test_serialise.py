"""Tests for the shared ``serialise`` materialisation step.

These exercise the single ``serialise -> hash`` function the live write path
and (later) the recording sink both reuse, so determinism is the headline
property: the same frame MUST yield identical bytes and an identical
``sha256:`` hash on every call, because record/replay byte-parity depends on
it.
"""

import datetime as dt
import hashlib
import io
import struct
from pathlib import Path

import pandas as pd
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from matplotlib.figure import Figure

from bookshelf._produce import serialise as serialise_module
from bookshelf._produce.serialise import (
    SerialisedObject,
    content_type_for,
    figure_svg,
    format_from_suffix,
    serialise,
)


def _frame() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "year": [2000, 2001, 2002],
            "value": [1.5, 2.5, 3.5],
            "region": ["a", "b", "c"],
        }
    )


def test_serialise_dataframe_is_deterministic() -> None:
    """The same frame serialises to identical bytes and hash across two calls."""
    df = _frame()
    first = serialise(df, type="timeseries")
    second = serialise(df, type="timeseries")

    assert first.data == second.data
    assert first.hash == second.hash
    # A fresh, equal frame (not the same object) lands on the same bytes too.
    assert serialise(_frame(), type="timeseries").data == first.data


def test_serialise_dataframe_hash_matches_content() -> None:
    """The returned hash is the canonical ``sha256:<hex>`` of the bytes."""
    result = serialise(_frame(), type="timeseries")
    assert result.hash == f"sha256:{hashlib.sha256(result.data).hexdigest()}"
    assert result.content_type == "application/vnd.apache.parquet"


def test_serialise_dataframe_round_trips_via_polars() -> None:
    """The parquet bytes read back through polars as the original frame."""
    df = _frame()
    result = serialise(df, type="timeseries")
    restored = pl.read_parquet(io.BytesIO(result.data))
    assert restored.equals(df)


def test_serialise_tabular_uses_parquet() -> None:
    """``tabular`` takes the same parquet path as ``timeseries``."""
    df = _frame()
    assert serialise(df, type="tabular").data == serialise(df, type="timeseries").data


def test_serialise_polars_and_pandas_agree() -> None:
    """A pandas frame serialises to the same bytes as the equivalent polars frame.

    Both convert through Arrow, so the shared writer yields identical bytes :
    which keeps a record produced by either frontend replayable.
    """
    df = _frame()
    pandas_bytes = serialise(df.to_pandas(), type="timeseries")
    assert pandas_bytes.data == serialise(df, type="timeseries").data


@pytest.mark.parametrize(
    "column",
    [
        pytest.param(pl.Series(["a", None]), id="string"),
        pytest.param(pl.Series([b"x", b"y"]), id="binary"),
        pytest.param(pl.Series([[1], [2, 3]]), id="list"),
        pytest.param(pl.Series([["a"], ["b", "c"]]), id="list-of-string"),
        pytest.param(pl.Series([{"k": "a"}, {"k": "b"}]), id="struct"),
        pytest.param(pl.Series(["a", "b", "a"], dtype=pl.Categorical), id="categorical"),
    ],
)
def test_serialise_polars_and_pandas_agree_per_column_type(column: pl.Series) -> None:
    """pandas and polars pick different Arrow offset and index widths, which must not reach the bytes."""
    df = pl.DataFrame({"column": column})

    assert serialise(df.to_pandas(), type="tabular").data == serialise(df, type="tabular").data


def test_serialise_polars_nanosecond_and_microsecond_arrays_agree() -> None:
    values = [[dt.datetime(2000, 1, 1), dt.datetime(2001, 6, 30, 12, 30)]]
    frames = [
        pl.DataFrame({"at": pl.Series(values, dtype=pl.Array(pl.Datetime(unit), 2))})
        for unit in ("ns", "us")
    ]

    assert serialise(frames[0], type="tabular").data == serialise(frames[1], type="tabular").data


def test_serialise_nanosecond_and_microsecond_timestamps_agree() -> None:
    """pandas 2 parses timestamps to nanoseconds and pandas 3 to microseconds, which must not reach the bytes."""
    observed = pd.to_datetime(["2000-01-01T00:00:00", "2001-06-30T12:30:00", None], utc=True)
    nanoseconds = pd.DataFrame({"observed": observed.astype("datetime64[ns, UTC]")})
    microseconds = pd.DataFrame({"observed": observed.astype("datetime64[us, UTC]")})

    assert (
        serialise(nanoseconds, type="tabular").data == serialise(microseconds, type="tabular").data
    )


def test_serialise_stores_timestamps_as_microseconds_keeping_the_time_zone() -> None:
    nanoseconds = pa.timestamp("ns", "Pacific/Auckland")
    table = pa.table(
        {
            "at": pa.array([1_000], nanoseconds),
            "naive": pa.array([1_000], pa.timestamp("s")),
            "within": pa.array([[1_000]], pa.list_(nanoseconds)),
            "nested": pa.array([{"at": 1_000}], pa.struct([("at", nanoseconds)])),
            "fixed": pa.array([[1_000]], pa.list_(nanoseconds, 1)),
            "mapped": pa.array([[("k", 1_000)]], pa.map_(pa.string(), nanoseconds)),
        }
    )

    schema = pq.read_schema(io.BytesIO(serialise(_ArrowFrame(table), type="tabular").data))

    microseconds = pa.timestamp("us", "Pacific/Auckland")
    assert schema.field("at").type == microseconds
    assert schema.field("naive").type == pa.timestamp("us")
    assert schema.field("within").type.value_type == microseconds
    assert schema.field("nested").type.field("at").type == microseconds
    assert schema.field("fixed").type.value_type == microseconds
    assert schema.field("mapped").type.item_type.unit == "us"


@pytest.mark.parametrize(
    "column",
    [
        pytest.param(pa.array([1_000_001], pa.timestamp("ns")), id="flat"),
        pytest.param(pa.array([[1_000_001]], pa.list_(pa.timestamp("ns"))), id="list"),
        pytest.param(
            pa.array([[1_000_001]], pa.list_(pa.timestamp("ns"), 1)), id="fixed-size-list"
        ),
    ],
)
def test_serialise_refuses_a_timestamp_finer_than_a_microsecond(column: pa.Array) -> None:
    frame = _ArrowFrame(pa.table({"observed": column}))

    with pytest.raises(ValueError, match="'observed'.*microsecond"):
        serialise(frame, type="tabular")


class _ArrowFrame:
    """A frame whose ``to_arrow`` hands back a prepared table, as polars does."""

    def __init__(self, table: pa.Table) -> None:
        self._table = table

    def to_arrow(self) -> pa.Table:
        return self._table


def test_serialise_view_types_match_their_offset_equivalents() -> None:
    """A frontend that switches to Arrow view types must not change the bytes."""
    plain = pa.table(
        {
            "s": pa.array(["a", None], pa.large_string()),
            "b": pa.array([b"x", b"y"], pa.large_binary()),
        }
    )
    views = pa.table(
        {
            "s": pa.array(["a", None], pa.string_view()),
            "b": pa.array([b"x", b"y"], pa.binary_view()),
        }
    )

    assert (
        serialise(_ArrowFrame(views), type="tabular").data
        == serialise(_ArrowFrame(plain), type="tabular").data
    )


def test_serialise_document_passes_bytes_through() -> None:
    """A ``document`` blob is stored verbatim, hashed as-is."""
    blob = b'{"cells": [], "nbformat": 4}'
    result = serialise(blob, type="document")
    assert result == SerialisedObject(
        data=blob,
        hash=f"sha256:{hashlib.sha256(blob).hexdigest()}",
        content_type="application/octet-stream",
    )


def test_serialise_path_reads_file_bytes(tmp_path: Path) -> None:
    """A ``Path`` is read and stored verbatim regardless of resource type."""
    payload = b"<html><body>report</body></html>"
    path = tmp_path / "report.html"
    path.write_bytes(payload)

    result = serialise(path, type="document")
    assert result.data == payload
    assert result.hash == f"sha256:{hashlib.sha256(payload).hexdigest()}"


def test_serialise_prehashed_parquet_bytes_pass_through() -> None:
    """Already-serialised parquet bytes are not re-encoded for a parquet type."""
    buffer = io.BytesIO()
    _frame().write_parquet(buffer)
    raw = buffer.getvalue()

    result = serialise(raw, type="timeseries")
    assert result.data == raw
    assert result.content_type == "application/vnd.apache.parquet"


def test_serialise_rejects_dataframe_for_opaque_type() -> None:
    """A DataFrame for a non-parquet type is a usage error, not a silent pickle."""
    with pytest.raises(TypeError):
        serialise(_frame(), type="document")


def test_serialise_dataframe_declares_parquet_format() -> None:
    """A client-encoded DataFrame is definitively parquet."""
    assert serialise(_frame(), type="timeseries").format == "parquet"
    assert serialise(_frame(), type="tabular").format == "parquet"


def test_serialise_bytes_claims_no_format() -> None:
    """Raw bytes pass through unclaimed: the format is unknowable."""
    assert serialise(b"anything", type="timeseries").format is None
    assert serialise(b"anything", type="document").format is None


def test_serialise_path_infers_format_from_suffix(tmp_path: Path) -> None:
    """A Path input names its format via the filename suffix."""
    cases = {
        "data.parquet": "parquet",
        "data.pq": "parquet",
        "data.csv": "csv",
        "data.csv.gz": "csv.gz",
        "data.CSV": "csv",
        "notebook.ipynb": None,
    }
    for name, expected in cases.items():
        p = tmp_path / name
        p.write_bytes(b"payload")
        assert serialise(p, type="tabular").format == expected, name


@pytest.mark.parametrize("name", ["grid.nc", "grid.nc4", "grid.netcdf", "GRID.NC"])
def test_a_netcdf_suffix_claims_the_nc_format(name: str) -> None:
    assert format_from_suffix(name) == "nc"


def test_a_gridded_path_serialises_verbatim_as_nc(tmp_path: Path) -> None:
    path = tmp_path / "grid.nc"
    path.write_bytes(b"CDF\x01")

    serialised = serialise(path, type="gridded")

    assert (serialised.data, serialised.format) == (b"CDF\x01", "nc")


def _figure() -> Figure:
    fig = Figure()
    fig.add_subplot().bar(["a", "b", "c"], [1.5, 2.5, 3.5])
    return fig


def _png_width(data: bytes) -> int:
    width: int = struct.unpack(">I", data[16:20])[0]
    return width


def test_serialise_figure_is_deterministic() -> None:
    fig = _figure()

    assert serialise(fig, type="figure").hash == serialise(fig, type="figure").hash


def test_serialise_figure_leaves_the_matplotlib_version_out() -> None:
    assert b"Matplotlib version" not in serialise(_figure(), type="figure").data


def test_serialise_figure_is_a_png_master_2400_px_wide() -> None:
    result = serialise(_figure(), type="figure")

    assert result.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert _png_width(result.data) == 2400
    assert (result.content_type, result.format) == ("image/png", "png")


def test_serialise_figure_refuses_bytes_that_are_not_a_png() -> None:
    with pytest.raises(ValueError, match="png"):
        serialise(b"not a png", type="figure")


def test_serialise_figure_refuses_a_path_that_is_not_a_png(tmp_path: Path) -> None:
    path = tmp_path / "figure.png"
    path.write_bytes(b"not a png")

    with pytest.raises(ValueError, match="png"):
        serialise(path, type="figure")


def test_serialise_figure_passes_a_png_path_through(tmp_path: Path) -> None:
    data = serialise(_figure(), type="figure").data
    path = tmp_path / "figure.png"
    path.write_bytes(data)

    result = serialise(path, type="figure")

    assert (result.data, result.format, result.content_type) == (data, "png", "image/png")


def test_content_type_for_a_figure_is_png() -> None:
    assert content_type_for("figure") == "image/png"


def test_figure_svg_saves_the_same_bytes_twice() -> None:
    fig = _figure()

    assert figure_svg(fig) == figure_svg(fig)


def test_figure_svg_of_two_equal_figures_agrees() -> None:
    assert figure_svg(_figure()) == figure_svg(_figure())


def test_figure_svg_is_an_svg_without_a_date() -> None:
    data = figure_svg(_figure())

    assert data is not None
    assert b"<svg" in data
    assert b"<dc:date>" not in data


def test_figure_svg_returns_none_for_bytes_and_a_path(tmp_path: Path) -> None:
    data = serialise(_figure(), type="figure").data
    path = tmp_path / "figure.png"
    path.write_bytes(data)

    assert figure_svg(data) is None
    assert figure_svg(path) is None


def test_figure_svg_over_the_size_cap_returns_none_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(serialise_module, "MAX_FIGURE_SVG_BYTES", 10)

    with caplog.at_level("WARNING", logger="bookshelf._produce.serialise"):
        result = figure_svg(_figure())

    assert result is None
    assert len(caplog.records) == 1
    assert "10 byte limit" in caplog.records[0].getMessage()
