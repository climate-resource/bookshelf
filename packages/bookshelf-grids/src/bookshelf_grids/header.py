"""Describe a dataset as a JSON header: what a reader needs to pick a cut without opening the file.

The header carries the dimensions, each coordinate's values or a summary of them,
the variables with their dtype, shape, units and attributes,
the horizontal extent and the time range.
"""

import contextlib
import enum
import math
from collections.abc import Iterator, Mapping
from datetime import date, datetime
from typing import Any

import numpy as np
import xarray as xr

from bookshelf_grids.axes import GridAxes, GridKind, detect_axes

# A coordinate with more points than this is summarised by its first and last values and step.
MAX_LISTED_VALUES = 1000
# Coordinates are scanned for the extent and for defaults this many points at a time.
SCAN_BLOCK_POINTS = 4 * 1024 * 1024
_MAX_ATTRIBUTE_CHARS = 2000

# A JSON scalar, as a coordinate label or a picker default.
Scalar = float | int | str | bool | None


class CoordinateKind(enum.StrEnum):
    """What labels a dimension's points, which decides how a reader picks one.

    Attributes
    ----------
    TIME
        The CF time dimension.
    LATITUDE, LONGITUDE
        A rectilinear grid's map axes.
    HORIZONTAL
        Any other dimension of the horizontal grid, such as a curvilinear ``y`` or a HEALPix ``cell``.
    LABEL
        A coordinate of strings, such as scenario names.
    NUMERIC
        A coordinate of numbers, such as pressure levels or percentiles.
    INDEX
        A dimension with no coordinate variable, addressed by position alone.
    """

    TIME = "time"
    LATITUDE = "latitude"
    LONGITUDE = "longitude"
    HORIZONTAL = "horizontal"
    LABEL = "label"
    NUMERIC = "numeric"
    INDEX = "index"


def build_header(ds: xr.Dataset, defaults: Mapping[str, Scalar] | None = None) -> dict[str, Any]:
    """The JSON header of *ds*, with each dimension's picker starting at its entry in *defaults*.

    Coordinate arrays of up to ``MAX_LISTED_VALUES`` points are read whole, longer ones in part.
    """
    defaults = defaults or {}
    axes = detect_axes(ds)
    coordinates = [
        _coordinate(ds, str(dim), int(size), _kind(ds, str(dim), axes), defaults.get(str(dim)))
        for dim, size in ds.sizes.items()
    ]
    return {
        "dimensions": [{"name": str(n), "size": int(s)} for n, s in ds.sizes.items()],
        "variables": [
            _variable(str(name), var, is_coordinate=name in ds.coords)
            for name, var in [*ds.coords.items(), *ds.data_vars.items()]
        ],
        "attributes": json_attributes(ds.attrs),
        "coordinates": coordinates,
        "extent": _extent(ds, axes),
        "time_range": _time_range(coordinates),
    }


def coordinate_labels(values: np.ndarray) -> list[Scalar]:
    """Coordinate labels as JSON: numbers stay numbers and times become ISO strings."""
    # datetime64 at nanosecond precision lists as bare integers, so it is formatted first.
    if np.issubdtype(values.dtype, np.datetime64):
        return [None if np.isnat(v) else str(np.datetime_as_string(v, unit="s")) for v in values]
    return [_label(v) for v in values.tolist()]


def json_attributes(attrs: Mapping[Any, Any]) -> dict[str, Any]:
    """Attributes as JSON, with long text cut so one header cannot swamp a page."""
    return {str(k): _attribute(v) for k, v in attrs.items()}


def text(value: object) -> str | None:
    """*value* as a string, keeping ``None``."""
    return None if value is None else str(value)


def _kind(ds: xr.Dataset, dim: str, axes: GridAxes) -> CoordinateKind:
    grid = axes.grid
    if dim == axes.time:
        return CoordinateKind.TIME
    if grid is not None and dim in grid.dims:
        if grid.kind == GridKind.RECTILINEAR:
            return CoordinateKind.LATITUDE if dim == grid.dims[0] else CoordinateKind.LONGITUDE
        return CoordinateKind.HORIZONTAL
    if dim not in ds.variables or ds[dim].ndim != 1:
        return CoordinateKind.INDEX
    dtype = ds[dim].dtype
    if np.issubdtype(dtype, np.number) and not np.issubdtype(dtype, np.bool_):
        return CoordinateKind.NUMERIC
    return CoordinateKind.LABEL


def _coordinate(
    ds: xr.Dataset, dim: str, size: int, kind: CoordinateKind, default: Scalar
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "dimension": dim,
        "kind": kind.value,
        "size": size,
        "units": None,
        "values": [],
        "first": None,
        "last": None,
        "step": None,
        "default": default,
        "default_index": None,
    }
    if kind == CoordinateKind.INDEX:
        entry.update(first=0, last=size - 1, step=1 if size > 1 else None)
        if isinstance(default, int) and not isinstance(default, bool) and 0 <= default < size:
            entry["default_index"] = default
        return entry
    coord = ds[dim]
    entry["units"] = text(coord.attrs.get("units") or coord.encoding.get("units"))
    if size == 0:
        return entry
    if default is not None:
        entry["default_index"] = _nearest_index(coord, default)
    if size <= MAX_LISTED_VALUES:
        raw = coord.values
        entry["values"] = coordinate_labels(raw)
        head = raw[:2]
        last = raw[-1:]
    else:
        head = coord.isel({dim: slice(0, 2)}).values
        last = coord.isel({dim: slice(size - 1, size)}).values
    entry["first"] = coordinate_labels(head[:1])[0]
    entry["last"] = coordinate_labels(last)[0]
    if len(head) == 2:
        entry["step"] = _step(head[0], head[1])
    return entry


def _nearest_index(coord: xr.DataArray, default: Scalar) -> int | None:
    """The point *default* names, read in blocks: the nearest number or time, else the first label it matches.

    An exact label wins over one that only starts with *default*.
    """
    wanted = _comparable(coord.dtype, default)
    best: tuple[float, int] | None = None
    prefix: int | None = None
    for start, block in _blocks(coord):
        if wanted is not None:
            gaps = _gaps(block, wanted)
            if np.isfinite(gaps).any():
                at = int(np.argmin(gaps))
                if best is None or gaps[at] < best[0]:
                    best = (float(gaps[at]), start + at)
            continue
        for offset, label in enumerate(str(label) for label in coordinate_labels(block)):
            if label == str(default):
                return start + offset
            if prefix is None and label.startswith(str(default)):
                prefix = start + offset
    return best[1] if best is not None else prefix


def _comparable(dtype: np.dtype[Any], default: Scalar) -> Any:  # noqa: ANN401
    """*default* as a number or time to measure gaps against, or None to match it as a label."""
    if isinstance(default, bool) or default is None:
        return None
    with contextlib.suppress(ValueError, TypeError, OverflowError):
        if np.issubdtype(dtype, np.datetime64):
            return np.datetime64(str(default)).astype(dtype)
        if np.issubdtype(dtype, np.number):
            return float(default)
    return None


def _gaps(block: np.ndarray, wanted: Any) -> np.ndarray:  # noqa: ANN401
    """How far each point of *block* lies from *wanted*, infinite where a point is missing."""
    if np.issubdtype(block.dtype, np.datetime64):
        gaps: np.ndarray = np.abs((block - wanted).astype("int64").astype("float64"))
        gaps[np.isnat(block)] = np.inf
        return gaps
    gaps = np.abs(block.astype("float64") - wanted)
    gaps[~np.isfinite(gaps)] = np.inf
    return gaps


def _blocks(coord: xr.DataArray) -> Iterator[tuple[int, np.ndarray]]:
    """Each block of rows of *coord* with the row it starts at, so no copy holds the coordinate whole."""
    step = _block_rows(coord)
    for start in range(0, coord.shape[0], step):
        yield start, np.asarray(coord[start : start + step].values)


def _step(first: Any, second: Any) -> float | int | None:  # noqa: ANN401
    """The spacing of the first two points, in seconds for times and in units for numbers."""
    try:
        delta = second - first
    except TypeError:
        return None
    if isinstance(delta, np.timedelta64):
        return float(delta / np.timedelta64(1, "s"))
    if hasattr(delta, "total_seconds"):
        return float(delta.total_seconds())
    if isinstance(delta, np.integer | int):
        return int(delta)
    if isinstance(delta, np.floating | float) and math.isfinite(float(delta)):
        return float(delta)
    return None


def _extent(ds: xr.Dataset, axes: GridAxes) -> dict[str, float] | None:
    """The latitude and longitude bounds, ``None`` for a grid without them, such as HEALPix."""
    grid = axes.grid
    if grid is None or grid.latitude is None or grid.longitude is None:
        return None
    bounds = {}
    for name, (low, high) in (
        (grid.latitude, ("south", "north")),
        (grid.longitude, ("west", "east")),
    ):
        span = _finite_span(ds[name])
        if span is None:
            return None
        bounds[low], bounds[high] = span
    return bounds


def _block_rows(coord: xr.DataArray) -> int:
    """How many rows of *coord* make one block of at most ``SCAN_BLOCK_POINTS``, at least one."""
    per_row = max(1, coord.size // coord.shape[0]) if coord.ndim and coord.shape[0] else 1
    return max(1, SCAN_BLOCK_POINTS // per_row)


def scan_block_bytes(coord: xr.DataArray) -> int:
    """The most memory one block of a coordinate scan takes: read, copied to float64, masked and filtered."""
    if coord.ndim == 0 or coord.size == 0:
        return 0
    points = min(int(coord.size), _block_rows(coord) * (int(coord.size) // coord.shape[0]))
    return points * (coord.dtype.itemsize + 8 + 1 + 8)


def _finite_span(coord: xr.DataArray) -> tuple[float, float] | None:
    """The smallest and largest finite value, read in blocks of rows so no copy holds it whole."""
    if coord.ndim == 0 or coord.size == 0:
        return None
    lowest, highest = math.inf, -math.inf
    for _, raw in _blocks(coord):
        block = raw.astype("float64")
        finite = block[np.isfinite(block)]
        if finite.size:
            lowest, highest = min(lowest, float(finite.min())), max(highest, float(finite.max()))
    return None if lowest > highest else (lowest, highest)


def _time_range(coordinates: list[dict[str, Any]]) -> dict[str, Scalar] | None:
    """The first and last time, from the time coordinate already summarised."""
    time = next((c for c in coordinates if c["kind"] == CoordinateKind.TIME.value), None)
    if time is None or time["first"] is None:
        return None
    if time["values"]:
        listed = sorted(v for v in time["values"] if v is not None)
        if listed and all(isinstance(v, str) for v in listed):
            return {"start": listed[0], "end": listed[-1]}
    return {"start": time["first"], "end": time["last"]}


def _variable(name: str, var: xr.DataArray, *, is_coordinate: bool) -> dict[str, Any]:
    return {
        "name": name,
        "dims": [str(d) for d in var.dims],
        "shape": [int(s) for s in var.shape],
        "dtype": str(var.dtype),
        "is_coordinate": is_coordinate,
        "units": text(var.attrs.get("units") or var.encoding.get("units")),
        "long_name": text(var.attrs.get("long_name") or var.attrs.get("standard_name")),
        "attributes": json_attributes(var.attrs),
    }


def _label(value: Any) -> Scalar:  # noqa: ANN401
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, int | str):
        return value
    if value is None:
        return None
    # cftime dates and nanosecond integers from datetime64 land here.
    return str(value)


def _attribute(value: Any) -> Any:  # noqa: ANN401
    if isinstance(value, np.ndarray):
        return [_attribute(v) for v in value.tolist()]
    if isinstance(value, np.generic):
        return _attribute(value.item())
    if isinstance(value, list | tuple):
        return [_attribute(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if isinstance(value, str) and len(value) > _MAX_ATTRIBUTE_CHARS:
        return value[:_MAX_ATTRIBUTE_CHARS] + "…"
    if isinstance(value, bool | int | float | str) or value is None:
        return value
    return str(value)


__all__ = [
    "MAX_LISTED_VALUES",
    "CoordinateKind",
    "Scalar",
    "build_header",
    "coordinate_labels",
    "json_attributes",
    "text",
]
