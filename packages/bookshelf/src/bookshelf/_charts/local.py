"""A long read of a same-Book source held in a local file, as the platform's engine reads it.

A same-Book source is not on the platform until its Book is published,
so a local render reads it here: filters, then the year window, then ``topN``, then one row per series per year.
"""

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

import pandas as pd

from bookshelf._charts.values import LONG_X, LONG_Y, ChartValuesError, is_missing
from bookshelf._consume.frames import year_label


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
        frame = pd.read_csv(
            handle,
            keep_default_na=False,
            na_values=[""],
            dtype_backend="numpy_nullable",
            compression=compression,
        )
        return cls(frame, type=type)

    @classmethod
    def from_path(cls, path: Path, *, type: str = "timeseries") -> "LocalSource":
        """Read a parquet or CSV file, chosen by its suffix."""
        if path.suffix.lower() in {".parquet", ".pq"}:
            return cls(pd.read_parquet(path, dtype_backend="numpy_nullable"), type=type)
        return cls.from_csv(path, type=type)


def _wide(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[int, str]]:
    """The rows one per series with a column per year, and each year's column."""
    years: dict[int, str] = {}
    for column in frame.columns:
        if _is_year(column):
            label = int(year_label(column))
            if label in years:
                raise ChartValuesError(
                    f"Columns '{years[label]}' and '{column}' both hold year {label}."
                )
            years[label] = str(column)
    if years:
        return frame, dict(sorted(years.items()))
    if not {LONG_X, LONG_Y} <= set(frame.columns):
        raise ChartValuesError("This resource has no year axis, so it has no long shape.")
    dimensions = [column for column in frame.columns if column not in (LONG_X, LONG_Y)]
    series: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in frame.astype(object).to_dict(orient="records"):
        key = tuple(None if is_missing(row[name]) else row[name] for name in dimensions)
        cells = series.setdefault(key, dict(zip(dimensions, key)))
        cells[str(int(row[LONG_X]))] = row[LONG_Y]
    wide = pd.DataFrame(list(series.values()))
    labels = sorted({int(column) for column in wide.columns if str(column).isdigit()})
    for name in dimensions:
        wide[name] = wide[name].astype(frame[name].dtype)
    for label in labels:
        wide[str(label)] = wide[str(label)].astype("Float64")
    return wide, {label: str(label) for label in labels}


def _is_year(column: object) -> bool:
    return year_label(column).isdigit()


def read_local(
    source_file: LocalSource, source: Mapping[str, Any], filters: Mapping[str, list[str]]
) -> pd.DataFrame:
    """One filter set of *source*, read from *source_file* as long rows."""
    if source_file.type != "timeseries":
        raise ChartValuesError("This resource has no year axis, so it has no long shape.")
    wide, years = _wide(source_file.frame)
    dimensions = [column for column in wide.columns if column not in set(years.values())]
    for column, values in sorted(filters.items()):
        if column == LONG_X or not values:
            continue
        if column not in wide.columns:
            raise ChartValuesError(f"This resource has no column '{column}'.")
        keep = wide[column].isin(_coerced(values, wide[column])).fillna(False)
        wide = wide[keep.astype(bool).to_numpy()]
    window = source.get("years") or {}
    wanted = {int(value) for value in filters.get(LONG_X) or []}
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
    rows = [
        {
            **{name: row[name] for name in dimensions},
            LONG_X: label,
            LONG_Y: row[years[label]],
        }
        for row in wide.astype(object).to_dict(orient="records")
        for label in kept
    ]
    long = pd.DataFrame(rows, columns=[*dimensions, LONG_X, LONG_Y])
    for name in dimensions:
        long[name] = long[name].astype(wide[name].dtype)
    long[LONG_X] = long[LONG_X].astype("Int64")
    # A value that is no number is left as read, so the values layout names the source it came from.
    with contextlib.suppress(TypeError, ValueError):
        long[LONG_Y] = pd.to_numeric(long[LONG_Y]).astype("Float64")
    return long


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
            f"Cannot coerce value(s) {values!r} to {column.dtype}: {exc}"
        ) from exc
    return set(values)


def _top(wide: pd.DataFrame, columns: list[str], top_n: int) -> pd.DataFrame:
    """The *top_n* series with the largest latest non-null value, ties kept in file order."""

    def latest(row: Mapping[Any, Any]) -> float | None:
        values = [row[column] for column in columns if not is_missing(row[column])]
        return float(values[-1]) if values else None

    scores = [latest(row) for row in wide.astype(object).to_dict(orient="records")]
    order = sorted(
        range(len(scores)),
        key=lambda index: (scores[index] is None, -(scores[index] or 0.0), index),
    )
    return wide.iloc[order[:top_n]]


__all__ = ["LocalSource", "read_local"]
