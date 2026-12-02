"""The rows a chart can draw, laid out as the platform lays out its sealed values entry.

This ports the platform's ``services/chart_values.py`` to pandas,
so a local render writes the values a publish would.
The vectors in ``tests/chart_values`` were taken from the platform's publish and hold the two together.
"""

import io
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

import pandas as pd
import pyarrow as pa

ORIGIN_COLUMNS = ("source_volume", "source_book", "source_resource", "source_id", "source_panel")

# The long-read budget: the most rows a chart's values may hold across all its sources.
MAX_VALUES_ROWS = 500_000

# The axis columns a long read names its rows by.
LONG_X, LONG_Y = "year", "value"

_COMBINED = "combine:"

type Reader = Callable[[Mapping[str, Any], Mapping[str, list[str]]], pd.DataFrame]
"""Reads one filter set of a source as long rows: its dimensions, ``year`` and ``value``."""


class ChartValuesError(ValueError):
    """A chart's values cannot be derived, worded as the platform words the publish failure."""


def values_name(chart_name: str) -> str:
    """The entry a chart's values are published under."""
    return f"{chart_name}.values"


def drawn_fields(resource: Mapping[str, Any], source_id: str) -> set[str]:
    """Every row field the spec that *source_id* feeds can read, with combined names expanded."""
    source = next(source for source in resource["sources"] if source["id"] == source_id)
    fields = _spec_fields(spec_of(resource, source))
    return fields | {select["dimension"] for select in selects(resource)}


def spec_of(master: Mapping[str, Any], source: Mapping[str, Any]) -> Mapping[str, Any]:
    """The spec a source feeds: the chart's own, or its panel's or inset's."""
    if "spec" in master:
        spec: Mapping[str, Any] = master["spec"]
        return spec
    panel_id, _, inset = source["panel"].partition(".")
    panel = next(panel for panel in master["figure"]["panels"] if panel["id"] == panel_id)
    found: Mapping[str, Any] = panel["inset"]["spec"] if inset else panel["spec"]
    return found


def selects(master: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The chart's drop-down selects, which a figure declares once for every panel."""
    return list((master.get("spec") or master["figure"]).get("selects", []))


def _spec_fields(spec: Mapping[str, Any]) -> set[str]:
    fields = {_axis(spec["x"]), _axis(spec["y"]), *spec["series"]}
    if "y2" in spec:
        fields.add(spec["y2"]["field"])
    for layer in spec.get("layers", []):
        fields |= set(layer.get("where", {})) | set(layer.get("series", []))
        if "across" in layer:
            fields.add(layer["across"])
        fields |= _bound_fields(layer, ("low", "high"))
        for axis in ("x", "y"):
            fields |= _bound_fields(layer.get(axis) or {}, ("low", "high"))
    for annotation in spec.get("annotations", []):
        fields |= set(annotation.get("where", {})) | set(annotation.get("series", {}))
        if annotation.get("type") == "stripes" and "value" in annotation:
            fields.add(annotation["value"])
        for item in [*annotation.get("bars", []), *annotation.get("bands", [])]:
            fields |= set(item.get("where", {})) | _bound_fields(item, ("low", "high", "mid"))
    for encoding in spec.get("encodings", []):
        fields |= {encoding["dimension"], *encoding.get("where", {})}
    for override in spec.get("overrides", []):
        fields |= set(override.get("match", {}))
    fields |= {select["dimension"] for select in spec.get("selects", [])}
    if "highlight" in spec:
        fields.add(spec["highlight"]["dimension"])
        for kept in spec["highlight"].get("keep", []):
            fields |= set(kept)
    combine: Mapping[str, Sequence[str]] = spec.get("combine", {})
    expanded = set()
    for field in fields:
        expanded |= set(combine.get(field, [])) if field.startswith(_COMBINED) else {field}
    return expanded


def _axis(axis: str | Mapping[str, Any]) -> str:
    return axis if isinstance(axis, str) else str(axis["field"])


def _bound_fields(holder: Mapping[str, Any], keys: Iterable[str]) -> set[str]:
    return {
        holder[key]["field"]
        for key in keys
        if isinstance(holder.get(key), Mapping) and "field" in holder[key]
    }


@dataclass(frozen=True)
class SourceRows:
    """One source's drawn rows, already projected, and where they came from."""

    origin: Mapping[str, str]
    frame: pd.DataFrame


def is_null(value: object) -> bool:
    """Whether a cell is null. A NaN is a value, as it is to the platform."""
    return value is None or value is pd.NA


def is_missing(value: object) -> bool:
    """Whether a cell is null or NaN, neither of which a chart draws."""
    return is_null(value) or (isinstance(value, float) and math.isnan(value))


def _sort_key(value: object) -> tuple[bool, Any]:
    # Nulls sort last, as the platform's polars sort puts them.
    return (True, "") if is_null(value) else (False, value)


def arrow_series(values: Sequence[Any], arrow_type: pa.DataType) -> "pd.Series[Any]":
    """A column of *values* with an Arrow type, keeping a NaN apart from a null."""
    array = pa.array([None if is_null(value) else value for value in values], type=arrow_type)
    series: pd.Series[Any] = pa.chunked_array([array], type=arrow_type).to_pandas(
        types_mapper=pd.ArrowDtype
    )
    return series


def values_frame(parts: Sequence[SourceRows], *, x: str, y: str) -> pd.DataFrame:
    """Lay out every source's rows in one deterministic frame.

    Columns run x, y, the other drawn columns by name, then the origin columns.
    Rows keep the sources' order, and within a source sort by the other columns and then x.
    """
    for part in parts:
        reserved = sorted(set(part.frame.columns) & set(ORIGIN_COLUMNS))
        if reserved:
            raise ChartValuesError(
                f"Source '{part.origin['source_id']}' draws column '{reserved[0]}', "
                "whose name the values entry reserves for where a row came from"
            )
    dimensions = sorted({column for part in parts for column in part.frame.columns} - {x, y})
    laid_out = []
    for part in parts:
        try:
            conformed = _conform(part.frame, x=x, y=y, dimensions=dimensions)
        except (TypeError, ValueError) as err:
            raise ChartValuesError(
                f"Source '{part.origin['source_id']}' holds a '{x}' or '{y}' value "
                f"the values entry cannot store: {err}"
            ) from err
        columns = [conformed[key].tolist() for key in [*dimensions, x]]
        order = sorted(
            range(len(conformed)),
            key=lambda row: tuple(_sort_key(column[row]) for column in columns),
        )
        conformed = conformed.iloc[order].reset_index(drop=True)
        for name in ORIGIN_COLUMNS:
            conformed[name] = arrow_series([part.origin[name]] * len(conformed), pa.string())
        laid_out.append(conformed)
    if not laid_out:
        return pd.DataFrame(
            {
                x: arrow_series([], pa.int64()),
                y: arrow_series([], pa.float64()),
                **{name: arrow_series([], pa.string()) for name in ORIGIN_COLUMNS},
            }
        )
    return pd.concat(laid_out, ignore_index=True)


def _conform(frame: pd.DataFrame, *, x: str, y: str, dimensions: Sequence[str]) -> pd.DataFrame:
    """One source's rows in the shared column order and types."""
    size = len(frame)
    columns = {
        x: _numbers(frame[x], pa.int64())
        if x in frame
        else arrow_series([None] * size, pa.int64()),
        y: _numbers(frame[y], pa.float64())
        if y in frame
        else arrow_series([None] * size, pa.float64()),
    }
    for name in dimensions:
        columns[name] = (
            _text(frame[name]) if name in frame else arrow_series([None] * size, pa.string())
        )
    return pd.DataFrame({name: column.reset_index(drop=True) for name, column in columns.items()})


def _numbers(column: "pd.Series[Any]", arrow_type: pa.DataType) -> "pd.Series[Any]":
    values = column.astype(object).tolist()
    if pd.api.types.is_bool_dtype(column) or not (
        pd.api.types.is_numeric_dtype(column) or all(is_null(value) for value in values)
    ):
        bad = next(value for value in values if not is_null(value))
        raise ValueError(f"{bad!r} is not a number")
    if pa.types.is_integer(arrow_type):
        values = [value if is_null(value) else int(value) for value in values]
    return arrow_series(values, arrow_type)


def polars_text(value: float) -> str:
    """A float as the platform's cast to text writes it: Python's shortest form, with polars' exponents.

    Polars writes ``NaN``, keeps decimal notation down to 1e-5 where Python turns scientific at 1e-4,
    and writes a negative exponent without its leading zero.
    """
    if math.isnan(value):
        return "NaN"
    written = repr(value)
    if "e" not in written:
        return written
    mantissa, _, exponent = written.partition("e")
    power = int(exponent)
    if power == -5:
        sign = "-" if mantissa.startswith("-") else ""
        digits = mantissa.lstrip("-").replace(".", "").rstrip("0") or "0"
        return f"{sign}0.0000{digits}"
    return f"{mantissa}e{'+' if power > 0 else '-'}{abs(power)}"


def _text(column: "pd.Series[Any]") -> "pd.Series[Any]":
    """A dimension as the platform's cast to text writes it."""
    if pd.api.types.is_bool_dtype(column):
        convert: Any = lambda value: "true" if value else "false"  # noqa: E731
    elif pd.api.types.is_float_dtype(column):
        convert = polars_text
    else:
        convert = str
    values = column.astype(object).tolist()
    return arrow_series(
        [None if is_null(value) else convert(value) for value in values], pa.string()
    )


def _js_number(value: float) -> str:
    """A number as JavaScript's ``String`` writes it, for whole and ordinary floats alike."""
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    return repr(value)


def as_text(column: "pd.Series[Any]") -> "pd.Series[Any]":
    """A column's values as JavaScript's ``String`` writes them, which is how the charts package compares.

    A null stays null, so it never matches an option.
    """
    if pd.api.types.is_bool_dtype(column):
        return column.map(lambda value: pd.NA if is_null(value) else ("true" if value else "false"))
    if pd.api.types.is_float_dtype(column):
        return column.map(lambda value: pd.NA if is_null(value) else _js_number(float(value)))
    return column.map(lambda value: pd.NA if is_null(value) else str(value))


def drawn(
    frame: pd.DataFrame, fields: set[str], chart_selects: Sequence[Mapping[str, Any]]
) -> pd.DataFrame:
    """Keep only what the chart can draw: the fields it reads, and the select options it offers."""
    for select in chart_selects:
        dimension = select["dimension"]
        if dimension in frame.columns:
            options = {option["value"] for option in select["options"]}
            keep = as_text(frame[dimension]).map(options.__contains__).astype(bool)
            frame = frame[keep.to_numpy()]
    return frame[sorted(fields & set(frame.columns))].reset_index(drop=True)


def _is_series(
    frame: pd.DataFrame, dimensions: Sequence[str], key: Mapping[str, Any]
) -> "pd.Series[bool]":
    """Rows whose whole series identity is *key*, as the saved chart identifies a series.

    The identity holds every text or numeric dimension a row has a value in, with its type,
    so a null or a boolean is no part of it.
    """
    nothing = pd.Series(False, index=frame.index)
    identity = [column for column in dimensions if not pd.api.types.is_bool_dtype(frame[column])]
    if not set(key) <= set(identity):
        return nothing
    matches = pd.Series(True, index=frame.index)
    for column in identity:
        values = frame[column]
        if column not in key:
            matches &= values.isna().to_numpy()
            continue
        value = key[column]
        # A string only names a text value, and a number only a numeric one.
        numeric = pd.api.types.is_numeric_dtype(values) and not pd.api.types.is_bool_dtype(values)
        if numeric != (isinstance(value, int | float) and not isinstance(value, bool)):
            return nothing
        matches &= values.map(partial(_equals, wanted=value))
    return matches.astype(bool)


def _equals(cell: object, wanted: object) -> bool:
    return not is_null(cell) and cell == wanted


def read_source_rows(
    read: Reader, source: Mapping[str, Any], *, budget: int
) -> tuple[pd.DataFrame, int]:
    """A source's long rows as the saved chart reads them: one read per filter set, unioned, less exclusions.

    Returns the rows and how many were read to get them, which is what the budget is charged.
    """
    frames = []
    read_count = 0
    for filters in source.get("filters") or [{}]:
        frame = read(source, filters)
        read_count += len(frame)
        if read_count > budget:
            raise ChartValuesError(
                f"Source '{source['id']}' takes the chart past {MAX_VALUES_ROWS} rows of values"
            )
        frames.append(frame)
    frame = frames[0]
    # Taken across every read, since one that matched no years may carry no dimension columns.
    columns = dict.fromkeys(column for read in frames for column in read.columns)
    dimensions = [column for column in columns if column not in (LONG_X, LONG_Y)]
    if len(frames) > 1:
        # A row two filter sets both match is kept once, as is each series' year.
        frame = pd.concat(frames, ignore_index=True)
        keys = (
            frame[[*dimensions, LONG_X]]
            .astype(object)
            .map(lambda value: None if is_null(value) else value)
        )
        frame = frame[~keys.duplicated(keep="first").to_numpy()].reset_index(drop=True)
    for excluded in source.get("exclude") or []:
        frame = frame[~_is_series(frame, dimensions, excluded).to_numpy()].reset_index(drop=True)
    return frame, read_count


def derive_values(
    master: Mapping[str, Any],
    readers: Mapping[str, Reader],
    origins: Mapping[str, Mapping[str, str]],
) -> pd.DataFrame:
    """A chart's values, from each source's reader and origin, keyed by source id."""
    parts = []
    total = 0
    for source in master["sources"]:
        spec = spec_of(master, source)
        if (_axis(spec["x"]), _axis(spec["y"])) != (LONG_X, LONG_Y):
            raise ChartValuesError(
                f"Source '{source['id']}' feeds a spec that plots other than "
                f"'{LONG_X}' against '{LONG_Y}', which a source's long rows cannot fill"
            )
        try:
            frame, read_count = read_source_rows(
                readers[source["id"]], source, budget=MAX_VALUES_ROWS - total
            )
        except ChartValuesError as err:
            raise ChartValuesError(f"Source '{source['id']}': {err}") from err
        frame = drawn(frame, drawn_fields(master, source["id"]), selects(master))
        total += read_count
        parts.append(SourceRows(origin=origins[source["id"]], frame=frame))
    return values_frame(parts, x=LONG_X, y=LONG_Y)


def values_parquet(frame: pd.DataFrame) -> bytes:
    """The values as parquet, with the column types the platform's entry has."""
    import pyarrow.parquet as pq

    table = pa.Table.from_pandas(frame, preserve_index=False).replace_schema_metadata(None)
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression="zstd")
    return buffer.getvalue()


def values_rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """The values as the JSON rows a renderer draws from, with nulls as ``None``."""
    return [
        {str(name): None if is_missing(value) else value for name, value in row.items()}
        for row in frame.astype(object).to_dict(orient="records")
    ]


__all__ = [
    "MAX_VALUES_ROWS",
    "ORIGIN_COLUMNS",
    "ChartValuesError",
    "Reader",
    "SourceRows",
    "derive_values",
    "drawn",
    "drawn_fields",
    "selects",
    "spec_of",
    "values_frame",
    "values_name",
    "values_parquet",
    "values_rows",
]
