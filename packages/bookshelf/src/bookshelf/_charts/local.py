"""A long read of a same-Book source held in a local file, as the platform's engine reads it.

A same-Book source is not on the platform until its Book is published, so a local render reads it here.
A file spreading its years across columns is filtered, cut to the year window, ranked for ``topN``
and melted to one row per series per year.
A file holding its years in a ``year`` column is already long, so its rows are filtered,
and ``topN`` keeps the leading rows, as the engine does for that layout.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

import pandas as pd
import pyarrow as pa
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq

from bookshelf._charts.values import (
    LONG_X,
    LONG_Y,
    ChartValuesError,
    arrow_series,
    cells,
    is_missing,
    is_null,
)
from bookshelf._consume.frames import year_label

NO_LONG_SHAPE = "This resource has no year axis, so it has no long shape."


def arrow_frame(table: pa.Table) -> pd.DataFrame:
    """A table as pandas with Arrow types, which keep a null apart from a NaN as the platform does."""
    frame: pd.DataFrame = table.to_pandas(types_mapper=pd.ArrowDtype)
    return frame


@dataclass(frozen=True)
class LocalSource:
    """A source's rows as stored, and the resource type it is registered as."""

    frame: pd.DataFrame
    type: str = "timeseries"

    @classmethod
    def from_csv(
        cls,
        handle: IO[bytes] | Path,
        *,
        type: str = "timeseries",
        compression: Literal["infer", "gzip"] = "infer",
    ) -> "LocalSource":
        """Read a CSV as the platform's reader does: an empty cell is null, and nothing else is."""
        source: Any = handle
        if compression == "gzip":
            source = pa.input_stream(str(handle), compression="gzip")
        elif isinstance(handle, Path):
            source = str(handle)
        table = pa_csv.read_csv(
            source,
            convert_options=pa_csv.ConvertOptions(null_values=[""], strings_can_be_null=True),
        )
        return cls(arrow_frame(table), type=type)

    @classmethod
    def from_path(cls, path: Path, *, type: str = "timeseries") -> "LocalSource":
        """Read a parquet or CSV file, chosen by its suffix."""
        if path.suffix.lower() in {".parquet", ".pq"}:
            return cls(arrow_frame(pq.read_table(path)), type=type)
        return cls.from_csv(path, type=type)


def _arrow_typed(frame: pd.DataFrame) -> pd.DataFrame:
    if all(isinstance(dtype, pd.ArrowDtype) for dtype in frame.dtypes):
        return frame
    try:
        return arrow_frame(pa.Table.from_pandas(frame, preserve_index=False))
    except (pa.ArrowException, TypeError, ValueError) as exc:
        raise ChartValuesError(f"This resource's columns cannot be read: {exc}") from exc


def _year_columns(frame: pd.DataFrame) -> dict[int, str]:
    """Each year a file spreads across its columns, and the column holding it, in year order."""
    years: dict[int, str] = {}
    for column in frame.columns:
        if year_label(column).isdigit():
            label = int(year_label(column))
            if label in years:
                raise ChartValuesError(
                    f"Columns '{years[label]}' and '{column}' both hold year {label}."
                )
            years[label] = str(column)
    return dict(sorted(years.items()))


def _filtered(frame: pd.DataFrame, filters: Mapping[str, list[str]]) -> pd.DataFrame:
    for column, values in sorted(filters.items()):
        if column == LONG_X or not values:
            continue
        if column not in frame.columns:
            raise ChartValuesError(f"This resource has no column '{column}'.")
        keep = frame[column].isin(_coerced(values, frame[column])).fillna(False)
        frame = frame[keep.astype(bool).to_numpy()]
    return frame


def read_local(
    source_file: LocalSource, source: Mapping[str, Any], filters: Mapping[str, list[str]]
) -> pd.DataFrame:
    """One filter set of *source*, read from *source_file* as long rows."""
    if source_file.type != "timeseries":
        raise ChartValuesError(NO_LONG_SHAPE)
    frame = _arrow_typed(source_file.frame)
    years = _year_columns(frame)
    window = source.get("years") or {}
    listed = filters.get(LONG_X) or []
    if not years:
        return _read_long(frame, filters, window, listed, source.get("topN"))
    wide = _filtered(frame, filters)
    wanted = {int(value) for value in listed}
    kept = [
        label
        for label in years
        if (window.get("min") is None or label >= window["min"])
        and (window.get("max") is None or label <= window["max"])
        and (not wanted or label in wanted)
    ]
    top_n = source.get("topN")
    if top_n is not None:
        wide = _top(wide, [years[label] for label in kept], top_n)
    dimensions = [column for column in wide.columns if column not in set(years.values())]
    repeat = len(kept)
    columns: dict[str, Any] = {
        name: _arrow_series(
            [value for value in cells(wide[name]) for _ in range(repeat)], wide[name].dtype
        )
        for name in dimensions
    }
    columns[LONG_X] = _arrow_series([label for _ in range(len(wide)) for label in kept], pa.int64())
    by_year = [cells(wide[years[label]]) for label in kept]
    # Values stay as read, and the values layout casts them as the platform's strict cast does.
    columns[LONG_Y] = pd.Series(
        [column[row] for row in range(len(wide)) for column in by_year], dtype=object
    )
    return pd.DataFrame(columns, columns=[*dimensions, LONG_X, LONG_Y])


def _arrow_series(values: list[Any], dtype: Any) -> "pd.Series[Any]":  # noqa: ANN401
    arrow_type = dtype.pyarrow_dtype if isinstance(dtype, pd.ArrowDtype) else dtype
    return arrow_series(values, arrow_type)


def _read_long(
    frame: pd.DataFrame,
    filters: Mapping[str, list[str]],
    window: Mapping[str, Any],
    listed: list[str],
    top_n: int | None,
) -> pd.DataFrame:
    """Rows of a file holding its years in a column: filtered by row, and cut to the first ``topN``."""
    if LONG_X not in frame.columns:
        raise ChartValuesError(NO_LONG_SHAPE)
    if frame[LONG_X].isna().any():
        raise ChartValuesError(f"A row of this resource has no '{LONG_X}'.")
    frame = _filtered(frame, filters)
    year = frame[LONG_X]
    if listed:
        # Listed years answer the selection alone, as the engine's row predicate does.
        keep = year.isin(_coerced(listed, year))
    else:
        keep = pd.Series(True, index=frame.index)
        if window.get("min") is not None:
            keep &= year >= window["min"]
        if window.get("max") is not None:
            keep &= year <= window["max"]
    frame = frame[keep.fillna(False).astype(bool).to_numpy()]
    if top_n is not None:
        frame = frame.head(top_n)
    return frame.reset_index(drop=True)


def _coerced(values: list[str], column: "pd.Series[Any]") -> set[Any]:
    """Filter values read as the column's type, as the platform's engine reads a query-string value."""
    try:
        if pd.api.types.is_bool_dtype(column):
            return {value.lower() in {"true", "1", "yes"} for value in values}
        if pd.api.types.is_integer_dtype(column):
            return {int(value) for value in values}
        if pd.api.types.is_float_dtype(column):
            return {float(value) for value in values}
    except (TypeError, ValueError) as exc:
        raise ChartValuesError(
            f"Cannot coerce value(s) {values!r} to {_type_name(column)}: {exc}"
        ) from exc
    return set(values)


def _type_name(column: "pd.Series[Any]") -> str:
    """A column's type as the platform names it."""
    if pd.api.types.is_integer_dtype(column):
        return "Int64"
    if pd.api.types.is_float_dtype(column):
        return "Float64"
    return str(column.dtype)


def _rankable(value: object) -> float | None:
    """A cell as the engine ranks it: a number, or absent when it is null, NaN or not a number."""
    if is_null(value):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return None if is_missing(number) else number


def _top(wide: pd.DataFrame, columns: list[str], top_n: int) -> pd.DataFrame:
    """The *top_n* series with the largest latest value, ties kept in file order."""

    def latest(row: Mapping[Any, Any]) -> float | None:
        values = [number for column in columns if (number := _rankable(row[column])) is not None]
        return values[-1] if values else None

    by_column = {column: cells(wide[column]) for column in columns}
    scores = [
        latest({column: values[row] for column, values in by_column.items()})
        for row in range(len(wide))
    ]
    order = sorted(
        range(len(scores)),
        key=lambda index: (scores[index] is None, -(scores[index] or 0.0), index),
    )
    return wide.iloc[order[:top_n]]


__all__ = ["LocalSource", "arrow_frame", "read_local"]
