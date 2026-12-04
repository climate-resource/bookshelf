"""Write a dataset as sharded Zarr v3 chunked long in time, and read one cell's history back.

Each served variable is stored with its dimensions in the order time, extra dimensions, grid.
A chunk holds every time step of a small tile of cells at one point of each extra dimension,
so a cell's history is one ranged read of one chunk.
Chunks are grouped into shards, so a store holds a few large objects rather than many small ones.
The shard index sits at the start of each shard, so a reader finds a chunk without the object's size.

The source is read a shard at a time, so a build holds one shard however large the file is.
"""

import math
import warnings
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
import xarray as xr
import zarr
from zarr.abc.store import Store
from zarr.errors import ZarrUserWarning

from bookshelf_grids.axes import GridAxes, detect_axes
from bookshelf_grids.header import Scalar, coordinate_labels, json_attributes, text

LAYOUT = "grid-zarr-v1"
# A chunk holds about this much, so a cell's history costs one read of this size.
CHUNK_BYTES = 1024 * 1024
# A shard holds about this much, which bounds what a build holds in memory at once.
SHARD_BYTES = 128 * 1024 * 1024
# Attributes describing an encoding the stored values no longer carry.
_ENCODING_ATTRIBUTES = frozenset({"_FillValue", "missing_value", "scale_factor", "add_offset"})
_PACKING = _ENCODING_ATTRIBUTES | {"dtype"}


@dataclass(frozen=True)
class CellSeries:
    """One cell's values over time, averaged to calendar years when steps are shorter.

    Attributes
    ----------
    selection
        Each non-time dimension with its size, the index read and that point's label.
    steps
        The time steps the source holds.
    aggregation
        ``"annual-mean"`` when several steps fell in one year, otherwise ``None``.
    """

    variable: str
    units: str | None
    long_name: str | None
    years: tuple[int, ...]
    values: tuple[float | None, ...]
    selection: tuple[tuple[str, int, int, Scalar], ...]
    steps: int
    aggregation: str | None


def served_variables(ds: xr.Dataset, axes: GridAxes | None = None) -> list[str]:
    """The numeric data variables that span time and the whole horizontal grid."""
    axes = axes or detect_axes(ds)
    if axes.time is None or axes.grid is None:
        return []
    spans = {axes.time, *axes.grid.dims}
    return [
        str(name)
        for name, var in ds.data_vars.items()
        if spans <= {str(d) for d in var.dims} and _is_numeric(var.dtype)
    ]


def ordered_dims(var: xr.DataArray, axes: GridAxes) -> list[str]:
    """The variable's dimensions as stored: time, then the extra dimensions, then the grid."""
    assert axes.time is not None and axes.grid is not None
    grid = list(axes.grid.dims)
    extra = [str(d) for d in var.dims if str(d) != axes.time and str(d) not in grid]
    return [axes.time, *extra, *grid]


def chunking(
    sizes: Sequence[int], extra: int, itemsize: int
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The chunk and shard shapes for a variable of *sizes* in stored order.

    Time is whole, each of the *extra* dimensions after it is one point,
    and the grid dimensions share what is left of ``CHUNK_BYTES`` and ``SHARD_BYTES``.
    """
    steps, grid = sizes[0], list(sizes[1 + extra :])
    series = max(1, steps * itemsize)
    tile = _tile(grid, max(1, CHUNK_BYTES // series))
    budget = max(1, SHARD_BYTES // series)
    shard = list(tile)
    for i in reversed(range(len(grid))):
        others = math.prod(shard) // shard[i]
        fit = max(1, budget // others // tile[i])
        shard[i] = min(math.ceil(grid[i] / tile[i]), fit) * tile[i]
    lead = (steps, *([1] * extra))
    return (*lead, *tile), (*lead, *shard)


def build_cost(ds: xr.Dataset) -> int:
    """The bytes a build holds at once: a shard read, its encoded copy and the coordinates."""
    axes = detect_axes(ds)
    largest = 0
    for name in served_variables(ds, axes):
        var = ds[name]
        dims = ordered_dims(var, axes)
        extra = len(dims) - 1 - len(axes.grid.dims) if axes.grid else 0
        _, shard = chunking([int(ds.sizes[d]) for d in dims], extra, var.dtype.itemsize)
        largest = max(largest, math.prod(shard) * var.dtype.itemsize)
    coordinates = sum(int(ds[name].nbytes) for name in ds.coords)
    return 3 * largest + coordinates


def write(ds: xr.Dataset, dst: Path) -> list[str]:
    """Write every served variable of *ds* to a new store at *dst*, and return their names.

    Raises
    ------
    ValueError
        *ds* has no variable spanning time and the horizontal grid.
    """
    axes = detect_axes(ds)
    variables = served_variables(ds, axes)
    if not variables or axes.grid is None or axes.time is None:
        raise ValueError("No variable spans time and the horizontal grid, so none can be served.")
    store = zarr.storage.LocalStore(dst)
    root = zarr.create_group(
        store,
        zarr_format=3,
        attributes={
            "layout": LAYOUT,
            "time": axes.time,
            "grid": {"kind": axes.grid.kind.value, "dims": list(axes.grid.dims)},
            "variables": variables,
        },
    )
    dims = {d for name in variables for d in ds[name].dims}
    write_coordinates(root, ds, {str(d) for d in dims})
    for name in variables:
        _write_variable(root, ds[name], ordered_dims(ds[name], axes), len(axes.grid.dims))
    consolidate(store)
    return variables


def write_coordinates(root: zarr.Group, ds: xr.Dataset, dims: set[str]) -> None:
    """Store every coordinate of *ds* that spans only *dims*, as CF encodes it."""
    for name, coord in ds.coords.items():
        if not {str(d) for d in coord.dims} <= dims or coord.ndim == 0:
            continue
        # Packing would store labels a lookup could not match, so only the time encoding stays.
        plain = coord.variable.copy(deep=False)
        plain.encoding = {k: v for k, v in plain.encoding.items() if k not in _PACKING}
        variable = xr.conventions.encode_cf_variable(plain)
        values = np.asarray(variable.values)
        if values.dtype.kind in "OUS":
            values = values.astype(str)
        array = root.create_array(
            str(name),
            shape=values.shape,
            dtype=values.dtype if values.dtype.kind != "U" else str,
            dimension_names=[str(d) for d in coord.dims],
            attributes=stored_attributes(variable.attrs),
            fill_value=None,
        )
        array[...] = values


def stored_attributes(attrs: Mapping[Any, Any]) -> dict[str, Any]:
    """*attrs* as JSON, without the attributes of an encoding the stored values have shed."""
    return json_attributes({k: v for k, v in attrs.items() if k not in _ENCODING_ATTRIBUTES})


def consolidate(store: Store) -> None:
    """Gather every node's metadata into the root, so a reader opens the store in one read."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ZarrUserWarning)
        zarr.consolidate_metadata(store)


def _write_variable(root: zarr.Group, var: xr.DataArray, dims: list[str], grid: int) -> None:
    var = var.transpose(*dims)
    sizes = [int(s) for s in var.shape]
    chunks, shards = chunking(sizes, len(dims) - 1 - grid, var.dtype.itemsize)
    array = root.create_array(
        str(var.name),
        shape=sizes,
        dtype=var.dtype,
        chunks=chunks,
        shards={"shape": shards, "index_location": "start"},
        dimension_names=dims,
        attributes=stored_attributes(var.attrs),
        fill_value=fill_value(var.dtype),
    )
    for region in _shard_regions(sizes, shards):
        array[region] = np.asarray(var[region].values)


def _shard_regions(sizes: Sequence[int], shards: Sequence[int]) -> Iterator[tuple[slice, ...]]:
    """Every shard's region of an array of *sizes*, in storage order."""
    starts = [range(0, size, step) for size, step in zip(sizes, shards, strict=True)]
    for corner in product(*starts):
        yield tuple(
            slice(start, min(start + step, size))
            for start, step, size in zip(corner, shards, sizes, strict=True)
        )


def fill_value(dtype: np.dtype[Any]) -> Any:  # noqa: ANN401
    """What an unwritten chunk reads as: missing for floats, zero otherwise."""
    return np.nan if np.issubdtype(dtype, np.floating) else 0


def _tile(sizes: Sequence[int], points: int) -> list[int]:
    """A roughly square tile of at most *points* cells over grid dimensions of *sizes*."""
    if not sizes:
        return []
    side = max(1, int(points ** (1 / len(sizes))))
    tile = [min(size, side) for size in sizes]
    rest = math.prod(tile[:-1])
    tile[-1] = min(sizes[-1], max(1, points // rest))
    return tile


def _is_numeric(dtype: np.dtype[Any]) -> bool:
    return bool(np.issubdtype(dtype, np.integer) or np.issubdtype(dtype, np.floating))


async def open_store(store: Store) -> zarr.AsyncGroup:
    """Open a store this module or :mod:`bookshelf_grids.overview` wrote, in one read."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ZarrUserWarning)
        return await zarr.api.asynchronous.open_group(
            store=store, mode="r", zarr_format=3, use_consolidated=True
        )


async def read_cell_series(
    root: zarr.AsyncGroup, variable: str, at: Mapping[str, int | str]
) -> CellSeries:
    """The history of the cell *at* names, read from the one chunk that holds it.

    Every non-time dimension is held at its point in *at*, an index or a label, or at 0.
    A grid dimension's label is matched to the nearest point, any other's exactly.

    Raises
    ------
    KeyError
        *variable* is not stored, or *at* names a dimension it does not have.
    LookupError
        A point in *at* is outside its dimension or matches no label.
    """
    attrs = root.attrs
    if variable not in attrs["variables"]:
        raise KeyError(f"No served variable {variable!r}.")
    array = await root.getitem(variable)
    assert isinstance(array, zarr.AsyncArray)
    dims = [str(d) for d in array.metadata.dimension_names or ()]
    time, grid = str(attrs["time"]), set(attrs["grid"]["dims"])
    unknown = set(at) - set(dims[1:])
    if unknown:
        raise KeyError(f"{variable!r} has no dimension {sorted(unknown)[0]!r} to hold.")
    selection = []
    for dim, size in zip(dims[1:], array.shape[1:], strict=True):
        point = at.get(dim, 0)
        coord = await coordinate_array(root, dim)
        index = (
            point
            if isinstance(point, int)
            else point_index(await _values(coord), point, nearest=dim in grid)
        )
        if not 0 <= index < size:
            raise LookupError(f"Index {index} is outside {dim!r}, which has {size} points.")
        label: Scalar = index
        if coord is not None:
            label = coordinate_labels(np.asarray(await coord.getitem((index,))).reshape(1))[0]
        selection.append((dim, int(size), index, label))
    values = np.asarray(await array.getitem((slice(None), *(s[2] for s in selection))))
    time_coord = await coordinate_array(root, time)
    if time_coord is None:
        raise LookupError(f"{time!r} has no coordinate, so its steps have no years.")
    times = decode_times(await _values(time_coord), dict(time_coord.attrs))
    return cell_series(variable, dict(array.attrs), times, values, tuple(selection))


def cell_series(
    variable: str,
    attrs: Mapping[str, Any],
    times: np.ndarray,
    values: np.ndarray,
    selection: tuple[tuple[str, int, int, Scalar], ...],
) -> CellSeries:
    """Average *values* over each calendar year of *times*, keeping a yearly series as it is."""
    years = years_of(times)
    floats = np.asarray(values, dtype="float64")
    unique, inverse = np.unique(years, return_inverse=True)
    aggregation = None
    if unique.size < years.size:
        aggregation = "annual-mean"
        finite = np.isfinite(floats)
        sums = np.bincount(inverse, weights=np.where(finite, floats, 0.0), minlength=unique.size)
        counts = np.bincount(inverse, weights=finite.astype("float64"), minlength=unique.size)
        with np.errstate(invalid="ignore", divide="ignore"):
            floats = np.where(counts > 0, sums / counts, np.nan)
    else:
        floats = floats[np.argsort(years, kind="stable")]
    return CellSeries(
        variable=variable,
        units=text(attrs.get("units")),
        long_name=text(attrs.get("long_name") or attrs.get("standard_name")),
        years=tuple(int(y) for y in unique),
        values=tuple(float(v) if math.isfinite(v) else None for v in floats.tolist()),
        selection=selection,
        steps=int(years.size),
        aggregation=aggregation,
    )


def decode_times(raw: np.ndarray, attrs: Mapping[str, Any]) -> np.ndarray:
    """CF-encoded *raw* times as datetimes, or cftime dates for a calendar numpy cannot hold.

    Raises
    ------
    LookupError
        The times state no units, or their units do not decode.
    """
    units = attrs.get("units")
    if not isinstance(units, str):
        raise LookupError("The time coordinate states no units, so its steps have no years.")
    try:
        return np.asarray(
            xr.coding.times.decode_cf_datetime(raw, units, attrs.get("calendar", "standard"))
        )
    except Exception as err:
        raise LookupError(f"The time units {units!r} do not decode: {err}") from err


def years_of(times: np.ndarray) -> np.ndarray:
    """The calendar year of each time, a datetime or a cftime date.

    Raises
    ------
    LookupError
        The times are bare numbers, because their units did not decode.
    """
    if np.issubdtype(times.dtype, np.number):
        raise LookupError("The time coordinate does not decode, so its steps have no years.")
    if np.issubdtype(times.dtype, np.datetime64):
        return times.astype("datetime64[Y]").astype("int64") + 1970
    return np.asarray([t.year for t in times], dtype="int64")


def point_index(values: np.ndarray, label: str, *, nearest: bool) -> int:
    """The index of the point *label* names: the nearest number when *nearest*, else an exact match.

    Raises
    ------
    LookupError
        No point carries *label*, or *values* is empty.
    """
    if values.size:
        if np.issubdtype(values.dtype, np.number):
            try:
                wanted = float(label)
            except ValueError:
                wanted = math.nan
            if math.isfinite(wanted):
                gaps = np.abs(values.astype("float64") - wanted)
                if nearest and np.isfinite(gaps).any():
                    return int(np.nanargmin(gaps))
                matches = np.flatnonzero(gaps == 0)
                if matches.size:
                    return int(matches[0])
        else:
            labels = [str(v) for v in coordinate_labels(values)]
            if label in labels:
                return labels.index(label)
    raise LookupError(f"No point is labelled {label!r}.")


async def coordinate_array(root: zarr.AsyncGroup, path: str) -> zarr.AsyncArray[Any] | None:
    """The array at *path*, or ``None`` when there is none."""
    try:
        node = await root.getitem(path)
    except KeyError:
        return None
    return node if isinstance(node, zarr.AsyncArray) else None


async def _values(coord: zarr.AsyncArray[Any] | None) -> np.ndarray:
    if coord is None:
        return np.asarray([])
    return np.asarray(await coord.getitem(...))


__all__ = [
    "CHUNK_BYTES",
    "LAYOUT",
    "SHARD_BYTES",
    "CellSeries",
    "build_cost",
    "cell_series",
    "chunking",
    "coordinate_array",
    "open_store",
    "point_index",
    "read_cell_series",
    "served_variables",
    "write",
]
