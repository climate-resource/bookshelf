"""The rows a chart can draw, laid out as the platform lays out its sealed values entry.

This ports the platform's ``services/chart_values.py`` to pandas,
so a local render writes the values a publish would.
The vectors in ``tests/chart_values`` were taken from the platform's publish and hold the two together.
"""

import datetime
import io
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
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
        columns = [cells(conformed[key]) for key in [*dimensions, x]]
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


def cells(column: "pd.Series[Any]") -> list[Any]:
    """A column's values as Python scalars, read from Arrow where the column holds it.

    Reading the Arrow array keeps an integer an integer beside a null, and a NaN apart from a null.
    """
    if isinstance(column.dtype, pd.ArrowDtype):
        values: list[Any] = column.array.__arrow_array__().to_pylist()  # type: ignore[attr-defined]
        return values
    return [None if is_null(value) else value for value in column.astype(object).tolist()]


def _numbers(column: "pd.Series[Any]", arrow_type: pa.DataType) -> "pd.Series[Any]":
    """A column cast to a number as the platform's strict cast does: text that reads as one is accepted."""
    whole = pa.types.is_integer(arrow_type)
    numbers: list[int | float | None] = []
    for value in cells(column):
        if value is None:
            numbers.append(None)
        elif isinstance(value, bool | int | float):
            numbers.append(int(value) if whole else float(value))
        elif isinstance(value, str):
            try:
                numbers.append(int(value) if whole else float(value))
            except ValueError:
                raise ValueError(f"{value!r} is not a number") from None
        else:
            raise ValueError(f"{value!r} is not a number")
    return arrow_series(numbers, arrow_type)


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


# The fractional digits polars writes for a datetime of each Arrow unit.
_FRACTION_DIGITS = {"s": 3, "ms": 3, "us": 6, "ns": 9}


def _temporal_text(value: Any, arrow_type: pa.DataType | None) -> str | None:  # noqa: ANN401
    """A date, time or datetime as polars casts it to text, or None for any other value."""
    if isinstance(value, datetime.datetime) or (
        arrow_type is not None and pa.types.is_timestamp(arrow_type)
    ):
        unit = arrow_type.unit if arrow_type is not None else "us"
        nanoseconds = getattr(value, "nanosecond", 0)
        fraction = f"{value.microsecond:06d}{nanoseconds:03d}"[: _FRACTION_DIGITS[unit]]
        written = f"{value:%Y-%m-%d %H:%M:%S}.{fraction}"
        offset = value.utcoffset()
        if offset is not None:
            minutes = int(offset.total_seconds()) // 60
            sign = "-" if minutes < 0 else "+"
            written += f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"
        return written
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, datetime.time):
        return f"{value:%H:%M:%S}"
    return None


def _cell_text(value: Any, arrow_type: pa.DataType | None, float_text: Any) -> str:  # noqa: ANN401
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(float_text(value))
    temporal = _temporal_text(value, arrow_type)
    return str(value) if temporal is None else temporal


def _arrow_type(column: "pd.Series[Any]") -> pa.DataType | None:
    return column.dtype.pyarrow_dtype if isinstance(column.dtype, pd.ArrowDtype) else None


def _text(column: "pd.Series[Any]") -> "pd.Series[Any]":
    """A dimension as the platform's cast to text writes it."""
    arrow_type = _arrow_type(column)
    texts = [
        None if value is None else _cell_text(value, arrow_type, polars_text)
        for value in cells(column)
    ]
    return arrow_series(texts, pa.string())


def _js_number(value: float) -> str:
    """A number as the platform writes it for a select's comparison.

    It is Python's ``repr`` for a fraction, which is not always JavaScript's ``String``,
    but the values follow the platform's publish rather than the charts package.
    """
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    return repr(value)


def as_text(column: "pd.Series[Any]") -> list[str | None]:
    """A column's values as the platform writes them to compare with a select's options.

    A null stays null, so it never matches an option.
    """
    arrow_type = _arrow_type(column)
    return [
        None if value is None else _cell_text(value, arrow_type, _js_number)
        for value in cells(column)
    ]


def drawn(
    frame: pd.DataFrame, fields: set[str], chart_selects: Sequence[Mapping[str, Any]]
) -> pd.DataFrame:
    """Keep only what the chart can draw: the fields it reads, and the select options it offers."""
    for select in chart_selects:
        dimension = select["dimension"]
        if dimension in frame.columns:
            options = {option["value"] for option in select["options"]}
            keep = [text in options for text in as_text(frame[dimension])]
            frame = frame[keep]
    return frame[sorted(fields & set(frame.columns))].reset_index(drop=True)


def _is_series(
    frame: pd.DataFrame, dimensions: Sequence[str], key: Mapping[str, Any]
) -> list[bool]:
    """Rows whose whole series identity is *key*, as the saved chart identifies a series.

    The identity holds every text or numeric dimension a row has a value in, with its type,
    so a null or a boolean is no part of it.
    """
    nothing = [False] * len(frame)
    identity = [column for column in dimensions if not pd.api.types.is_bool_dtype(frame[column])]
    if not set(key) <= set(identity):
        return nothing
    matches = [True] * len(frame)
    for column in identity:
        values = cells(frame[column])
        if column not in key:
            matches = [match and value is None for match, value in zip(matches, values)]
            continue
        wanted = key[column]
        # A string only names a text value, and a number only a numeric one.
        numeric = pd.api.types.is_numeric_dtype(frame[column]) and not pd.api.types.is_bool_dtype(
            frame[column]
        )
        if numeric != (isinstance(wanted, int | float) and not isinstance(wanted, bool)):
            return nothing
        matches = [
            match and value is not None and value == wanted for match, value in zip(matches, values)
        ]
    return matches


def _key(value: object) -> object:
    """A cell as a union key, with a null and a NaN kept apart as the platform's ``unique`` keeps them."""
    if value is None:
        return ("null",)
    if isinstance(value, float) and math.isnan(value):
        return ("nan",)
    return value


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
        keyed = [cells(frame[name]) for name in [*dimensions, LONG_X]]
        seen: set[tuple[object, ...]] = set()
        first = []
        for row in zip(*keyed):
            key = tuple(_key(value) for value in row)
            first.append(key not in seen)
            seen.add(key)
        frame = frame[first].reset_index(drop=True)
    for excluded in source.get("exclude") or []:
        excluded_rows = _is_series(frame, dimensions, excluded)
        frame = frame[[not row for row in excluded_rows]].reset_index(drop=True)
    return frame, read_count


def drawn_sources(
    master: Mapping[str, Any], readers: Mapping[str, Reader]
) -> dict[str, pd.DataFrame]:
    """Each source's rows as the chart draws them, before the origin columns, keyed by source id."""
    frames = {}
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
        frames[source["id"]] = frame
    return frames


def derive_values(
    master: Mapping[str, Any],
    readers: Mapping[str, Reader],
    origins: Mapping[str, Mapping[str, str]],
) -> pd.DataFrame:
    """A chart's values, from each source's reader and origin, keyed by source id."""
    parts = [
        SourceRows(origin=origins[source_id], frame=frame)
        for source_id, frame in drawn_sources(master, readers).items()
    ]
    return values_frame(parts, x=LONG_X, y=LONG_Y)


def values_parquet(frame: pd.DataFrame) -> bytes:
    """The values as parquet, with the column types the platform's entry has."""
    import pyarrow.parquet as pq

    table = pa.Table.from_pandas(frame, preserve_index=False).replace_schema_metadata(None)
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression="zstd")
    return buffer.getvalue()


def values_rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """The values as the JSON rows a renderer draws from.

    A null, a NaN and an infinity are all ``None``, since JSON has no spelling for the last two
    and a chart draws none of them.
    A date or time is the platform's text for it, and a decimal is a float.
    """
    columns = {
        str(name): [_json_cell(value, _arrow_type(frame[name])) for value in cells(frame[name])]
        for name in frame.columns
    }
    return [dict(zip(columns, row)) for row in zip(*columns.values())]


def _json_cell(value: Any, arrow_type: pa.DataType | None) -> Any:  # noqa: ANN401
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None
    if isinstance(value, Decimal):
        return float(value)
    temporal = _temporal_text(value, arrow_type)
    return value if temporal is None else temporal


__all__ = [
    "MAX_VALUES_ROWS",
    "ORIGIN_COLUMNS",
    "ChartValuesError",
    "Reader",
    "SourceRows",
    "derive_values",
    "drawn",
    "drawn_sources",
    "drawn_fields",
    "selects",
    "spec_of",
    "values_frame",
    "values_name",
    "values_parquet",
    "values_rows",
]
