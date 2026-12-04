"""Write a dataset's coarsened map levels as Zarr v3, and read one map from the level that fits.

Each level is a mean over blocks of cells, stored per time step and extra-dimension combination,
so a map at viewer size reads one small chunk rather than striding the whole grid.
A rectilinear grid's blocks are weighted by cell area, the cosine of latitude,
and its finest level is about ``FINEST_WIDTH`` cells wide, each level after it half as wide.
A HEALPix grid in NESTED order averages each cell's four children, ``cell // 4``, at every level.
Other grids, and HEALPix in RING order, get no levels, so their maps are read from the file.

A variable's levels hold every combination of its extra dimensions up to ``MAX_COMBINATIONS``,
and past that only the default one.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
import xarray as xr
import zarr

from bookshelf_grids.axes import HEALPIX_ATTRIBUTES, HEALPIX_DIMENSION, GridAxes, GridKind
from bookshelf_grids.axes import detect_axes as _detect_axes
from bookshelf_grids.header import Scalar, coordinate_labels, text
from bookshelf_grids.zarr_layout import (
    consolidate,
    coordinate_array,
    decode_times,
    open_store,
    ordered_dims,
    point_index,
    served_variables,
    stored_attributes,
    write_coordinates,
)

LAYOUT = "grid-overview-v1"
FINEST_WIDTH = 720
# Levels stop before a map would be narrower than this.
COARSEST_WIDTH = 64
# A HEALPix level holds about as many cells as a FINEST_WIDTH map, and no fewer than nside 4.
HEALPIX_FINEST_CELLS = FINEST_WIDTH * FINEST_WIDTH // 2
HEALPIX_COARSEST_CELLS = 192
MAX_COMBINATIONS = 64
# A shard groups time steps up to about this much, which bounds what a build holds at once.
SHARD_BYTES = 32 * 1024 * 1024
_DTYPE = np.dtype("float32")


@dataclass(frozen=True)
class MapAxis:
    """One drawn axis of a map read from a level: each point averages *factor* source points."""

    name: str
    size: int
    factor: int
    values: list[Scalar]
    units: str | None


@dataclass(frozen=True)
class OverviewMap:
    """A map read from one level, with no y axis for a HEALPix grid."""

    variable: str
    units: str | None
    long_name: str | None
    y: MapAxis | None
    x: MapAxis
    selection: tuple[tuple[str, int, int, Scalar], ...]
    values: np.ndarray
    level: int


def factors(ds: xr.Dataset, axes: GridAxes | None = None) -> list[int]:
    """The source cells each level averages along a map axis, finest first, or none for this grid.

    For a rectilinear grid a factor is the side of a block, for HEALPix the cells in a block.
    """
    axes = axes or _detect_axes(ds)
    grid = axes.grid
    if grid is None:
        return []
    if grid.kind == GridKind.RECTILINEAR:
        # Blocks are square, so the longer axis decides how far each level coarsens.
        width = max(int(ds.sizes[d]) for d in grid.dims)
        first = max(1, math.ceil(width / FINEST_WIDTH))
        levels = [first]
        while math.ceil(width / (levels[-1] * 2)) >= COARSEST_WIDTH:
            levels.append(levels[-1] * 2)
        return levels
    if grid.kind == GridKind.HEALPIX and _is_nested_sphere(ds):
        cells = int(ds.sizes[HEALPIX_DIMENSION])
        first = 1
        while cells // first > HEALPIX_FINEST_CELLS:
            first *= 4
        levels = [first]
        while cells // (levels[-1] * 4) >= HEALPIX_COARSEST_CELLS:
            levels.append(levels[-1] * 4)
        return levels
    return []


def build_cost(ds: xr.Dataset) -> int:
    """The bytes a build holds at once: one source step worked in float64, and a shard per level."""
    axes = _detect_axes(ds)
    levels = factors(ds, axes)
    if not levels or axes.grid is None:
        return 0
    cells = math.prod(int(ds.sizes[d]) for d in axes.grid.dims)
    steps = _shard_steps(ds, axes, levels)
    shards = sum(steps * math.prod(_level_shape(ds, axes, f)) for f in levels)
    return 6 * cells * 8 + shards * _DTYPE.itemsize


def write(ds: xr.Dataset, dst: Path, defaults: Mapping[str, int] | None = None) -> list[str]:
    """Write the levels of every served variable of *ds* to a new store at *dst*.

    *defaults* holds the index each extra dimension starts at, which a variable with too many
    combinations stores alone. A dimension it does not name starts at 0.
    Returns the variables written, none for a grid that gets no levels.
    """
    axes = _detect_axes(ds)
    levels = factors(ds, axes)
    variables = served_variables(ds, axes) if levels else []
    store = zarr.storage.LocalStore(dst)
    grid = axes.grid
    shapes = [_level_shape(ds, axes, f) for f in levels]
    stored = {name: _stored_points(ds[name], axes, defaults or {}) for name in variables}
    root = zarr.create_group(
        store,
        zarr_format=3,
        attributes={
            "layout": LAYOUT,
            "time": axes.time,
            "grid": {
                "kind": grid.kind.value,
                "dims": list(grid.dims),
                "sizes": [int(ds.sizes[d]) for d in grid.dims],
            }
            if grid
            else None,
            "levels": [
                {"factor": f, "shape": list(shape)} for f, shape in zip(levels, shapes, strict=True)
            ],
            "variables": {name: stored[name] for name in variables},
            "sizes": {d: int(ds.sizes[d]) for name in variables for d in stored[name]},
        },
    )
    if variables and grid is not None and axes.time is not None:
        extra = {d for name in variables for d in stored[name]}
        write_coordinates(root, ds, {axes.time, *extra})
        _write_level_coordinates(root, ds, axes, levels)
        steps = _shard_steps(ds, axes, levels)
        for name in variables:
            _write_variable(root, ds[name], axes, levels, shapes, stored[name], steps)
    consolidate(store)
    return variables


def _stored_points(
    var: xr.DataArray, axes: GridAxes, defaults: Mapping[str, int]
) -> dict[str, list[int]]:
    """The points of each extra dimension a variable's levels hold."""
    sizes = {d: int(var.sizes[d]) for d in ordered_dims(var, axes)[1 : -len(axes.grid.dims)]}  # type: ignore[union-attr]
    if math.prod(sizes.values()) <= MAX_COMBINATIONS:
        return {d: list(range(n)) for d, n in sizes.items()}
    return {d: [defaults.get(d, 0) if 0 <= defaults.get(d, 0) < n else 0] for d, n in sizes.items()}


def _write_level_coordinates(
    root: zarr.Group, ds: xr.Dataset, axes: GridAxes, levels: Sequence[int]
) -> None:
    """Store each rectilinear level's latitudes and longitudes, the mean over each block."""
    grid = axes.grid
    if grid is None or grid.kind != GridKind.RECTILINEAR:
        return
    for level, factor in enumerate(levels):
        group = root.create_group(str(level))
        for dim, name in zip(grid.dims, (grid.latitude, grid.longitude), strict=True):
            assert name is not None
            coord = ds[name]
            points = np.asarray(coord.values, dtype="float64")
            if name == grid.longitude:
                values = _longitude_means(points, factor)
            else:
                values = _block_mean_1d(points, factor)
            array = group.create_array(
                dim,
                shape=values.shape,
                dtype="float64",
                dimension_names=[dim],
                attributes=stored_attributes(coord.attrs),
                fill_value=None,
            )
            array[...] = values


def _write_variable(
    root: zarr.Group,
    var: xr.DataArray,
    axes: GridAxes,
    levels: Sequence[int],
    shapes: Sequence[tuple[int, ...]],
    stored: Mapping[str, list[int]],
    steps: int,
) -> None:
    dims = ordered_dims(var, axes)
    var = var.transpose(*dims)
    time = int(var.sizes[dims[0]])
    lead = [len(points) for points in stored.values()]
    arrays = []
    for level, shape in enumerate(shapes):
        group = root.require_group(str(level))
        arrays.append(
            group.create_array(
                str(var.name),
                shape=(time, *lead, *shape),
                dtype=_DTYPE,
                chunks=(1, *([1] * len(lead)), *shape),
                shards={"shape": (steps, *([1] * len(lead)), *shape), "index_location": "start"},
                dimension_names=[*dims[: 1 + len(lead)], *axes.grid.dims],  # type: ignore[union-attr]
                attributes=stored_attributes(var.attrs),
                fill_value=np.nan,
            )
        )
    weights = _weights(var, axes)
    for position in product(*(range(n) for n in lead)):
        source = tuple(points[i] for points, i in zip(stored.values(), position, strict=True))
        for start in range(0, time, steps):
            stop = min(start + steps, time)
            blocks = [np.empty((stop - start, *shape), dtype=_DTYPE) for shape in shapes]
            for t in range(start, stop):
                cells = np.asarray(var[(t, *source)].values, dtype="float64")
                for block, means in zip(
                    blocks, _level_means(cells, weights, axes, levels), strict=True
                ):
                    block[t - start] = means
            for array, block in zip(arrays, blocks, strict=True):
                region: tuple[slice | int, ...] = (slice(start, stop), *position)
                array[region] = block


def _level_means(
    cells: np.ndarray, weights: np.ndarray | None, axes: GridAxes, levels: Sequence[int]
) -> list[np.ndarray]:
    """Each level's mean of one step, built up from the finest so every level is exact."""
    finite = np.isfinite(cells)
    grid = axes.grid
    assert grid is not None
    if grid.kind == GridKind.HEALPIX:
        total, weight = np.where(finite, cells, 0.0), finite.astype("float64")
        step, reduce = 4, _sum_nested
    else:
        assert weights is not None
        w = np.broadcast_to(weights, cells.shape)
        total, weight = np.where(finite, cells * w, 0.0), np.where(finite, w, 0.0)
        step, reduce = 2, _sum_blocks
    total, weight = reduce(total, levels[0]), reduce(weight, levels[0])
    means = []
    for level in range(len(levels)):
        if level:
            total, weight = reduce(total, step), reduce(weight, step)
        with np.errstate(invalid="ignore", divide="ignore"):
            means.append(np.where(weight > 0, total / weight, np.nan))
    return means


def _sum_blocks(values: np.ndarray, factor: int) -> np.ndarray:
    """Sum *values* over *factor* by *factor* blocks, padding the edges with zeros."""
    if factor == 1:
        return values
    rows, cols = (math.ceil(n / factor) * factor for n in values.shape)
    padded = np.zeros((rows, cols))
    padded[: values.shape[0], : values.shape[1]] = values
    summed: np.ndarray = padded.reshape(rows // factor, factor, cols // factor, factor).sum(
        axis=(1, 3)
    )
    return summed


def _sum_nested(values: np.ndarray, factor: int) -> np.ndarray:
    """Sum NESTED HEALPix *values* over each run of *factor* cells, which share a parent."""
    return values if factor == 1 else values.reshape(-1, factor).sum(axis=1)


def _block_mean_1d(values: np.ndarray, factor: int) -> np.ndarray:
    blocks = math.ceil(values.size / factor)
    padded = np.full(blocks * factor, np.nan)
    padded[: values.size] = values
    with np.errstate(invalid="ignore"):
        means: np.ndarray = np.nanmean(padded.reshape(blocks, factor), axis=1)
    return means


def _longitude_means(points: np.ndarray, factor: int) -> np.ndarray:
    """The mean longitude of each block, taken across the seam and kept in the axis's own range."""
    low = -180.0 if np.nanmin(points, initial=0.0) < 0 else 0.0
    means = _block_mean_1d(np.degrees(np.unwrap(np.radians(points))), factor)
    wrapped: np.ndarray = (means - low) % 360.0 + low
    return wrapped


def _weights(var: xr.DataArray, axes: GridAxes) -> np.ndarray | None:
    """Each cell's area on the sphere, up to a constant, for a rectilinear grid of any spacing."""
    grid = axes.grid
    if grid is None or grid.kind != GridKind.RECTILINEAR or grid.latitude is None:
        return None
    assert grid.longitude is not None
    latitude = np.clip(_edges(var[grid.latitude].values), -90.0, 90.0)
    rows = np.abs(np.diff(np.sin(np.radians(latitude))))
    # Unwrapped, so a grid crossing the seam keeps its true widths.
    longitude = np.degrees(np.unwrap(np.radians(np.asarray(var[grid.longitude].values, "float64"))))
    columns = np.abs(np.diff(_edges(longitude)))
    weights: np.ndarray = np.outer(rows, columns)
    return weights


def _edges(centres: object) -> np.ndarray:
    """Cell edges halfway between *centres*, with the outer cells as wide as their neighbours."""
    points = np.asarray(centres, dtype="float64")
    if points.size < 2:
        return np.array([points[0] - 0.5, points[0] + 0.5]) if points.size else points
    middle = (points[1:] + points[:-1]) / 2
    return np.concatenate([[2 * points[0] - middle[0]], middle, [2 * points[-1] - middle[-1]]])


def _level_shape(ds: xr.Dataset, axes: GridAxes, factor: int) -> tuple[int, ...]:
    grid = axes.grid
    assert grid is not None
    return tuple(math.ceil(int(ds.sizes[d]) / factor) for d in grid.dims)


def _shard_steps(ds: xr.Dataset, axes: GridAxes, levels: Sequence[int]) -> int:
    """How many time steps a shard of the finest level holds within ``SHARD_BYTES``."""
    assert axes.time is not None
    finest = math.prod(_level_shape(ds, axes, levels[0])) * _DTYPE.itemsize
    return max(1, min(int(ds.sizes[axes.time]), SHARD_BYTES // max(1, finest)))


def _is_nested_sphere(ds: xr.Dataset) -> bool:
    """Whether the HEALPix grid is in NESTED order and covers the whole sphere in cell order."""
    sources = [ds.attrs]
    if HEALPIX_DIMENSION in ds.variables:
        sources.insert(0, ds[HEALPIX_DIMENSION].attrs)
    attrs = next((a for a in sources if all(k in a for k in HEALPIX_ATTRIBUTES)), None)
    if attrs is None or str(attrs["healpix_order"]).lower() not in {"nested", "nest"}:
        return False
    nside = int(attrs["healpix_nside"])
    cells = int(ds.sizes[HEALPIX_DIMENSION])
    if cells != 12 * nside * nside:
        return False
    if HEALPIX_DIMENSION not in ds.variables:
        return True
    return bool(np.array_equal(np.asarray(ds[HEALPIX_DIMENSION].values), np.arange(cells)))


async def read_map(
    root: zarr.AsyncGroup, variable: str, *, width: int, at: Mapping[str, int | str]
) -> OverviewMap | None:
    """The map of *variable* at *at* from the finest level at most *width* points across.

    Every dimension but the grid is held at its point in *at*, an index or a label, or at 0.
    Returns ``None`` when the levels do not hold that map: the variable has none,
    or *at* picks a combination of extra dimensions that was not stored.

    Raises
    ------
    KeyError
        *at* names a dimension the variable does not have.
    LookupError
        A point in *at* is outside its dimension or matches no label.
    """
    attrs = root.attrs
    stored: Mapping[str, list[int]] | None = attrs["variables"].get(variable)
    levels: list[dict[str, Any]] = attrs["levels"]
    if stored is None or not levels:
        return None
    grid_dims = list(attrs["grid"]["dims"])
    time = str(attrs["time"])
    unknown = set(at) - {time, *stored, *grid_dims}
    if unknown:
        raise KeyError(f"{variable!r} has no dimension {sorted(unknown)[0]!r}.")
    level = _choose(levels, width)
    array = await root.getitem(f"{level}/{variable}")
    assert isinstance(array, zarr.AsyncArray)
    selection = []
    time_index, time_label = await _time_point(root, time, at.get(time, 0), int(array.shape[0]))
    selection.append((time, int(array.shape[0]), time_index, time_label))
    position = []
    for dim, points in stored.items():
        coord = await coordinate_array(root, dim)
        recorded = attrs.get("sizes", {}).get(dim)
        if recorded is None:
            # Written before sizes were recorded, so the file answers instead.
            return None
        size = int(recorded)
        index = await _extra_index(coord, dim, at.get(dim, 0), size)
        if index not in points:
            return None
        position.append(points.index(index))
        label: Scalar = index
        if coord is not None:
            label = coordinate_labels(np.asarray(await coord.getitem((index,))).reshape(1))[0]
        selection.append((dim, size, index, label))
    values = np.asarray(
        await array.getitem((time_index, *position, *([slice(None)] * len(grid_dims)))),
        dtype="float64",
    )
    grid: Mapping[str, Any] = attrs["grid"]
    axes = await _map_axes(root, level, grid, int(levels[level]["factor"]))
    return OverviewMap(
        variable=variable,
        units=text(array.attrs.get("units")),
        long_name=text(array.attrs.get("long_name") or array.attrs.get("standard_name")),
        y=axes[0],
        x=axes[1],
        selection=tuple(selection),
        values=values.reshape(1, -1) if values.ndim == 1 else values,
        level=level,
    )


def _choose(levels: Sequence[Mapping[str, Any]], width: int) -> int:
    """The finest level at most *width* along each axis, or the coarsest when every level is wider."""
    for index, level in enumerate(levels):
        if max(int(n) for n in level["shape"]) <= width:
            return index
    return len(levels) - 1


async def _time_point(
    root: zarr.AsyncGroup, time: str, point: int | str, size: int
) -> tuple[int, Scalar]:
    coord = await coordinate_array(root, time)
    labels: list[Scalar] = []
    if coord is not None:
        raw = np.asarray(await coord.getitem(...))
        try:
            labels = coordinate_labels(decode_times(raw, dict(coord.attrs)))
        except LookupError:
            labels = coordinate_labels(raw)
    if isinstance(point, int):
        index = point
    else:
        matches = [i for i, label in enumerate(labels) if str(label) == point]
        if not matches:
            raise LookupError(f"{time!r} has no point labelled {point!r}.")
        index = matches[0]
    if not 0 <= index < size:
        raise LookupError(f"Index {index} is outside {time!r}, which has {size} points.")
    return index, labels[index] if labels else index


async def _extra_index(
    coord: zarr.AsyncArray[Any] | None, dim: str, point: int | str, size: int
) -> int:
    if isinstance(point, int):
        index = point
    else:
        if coord is None:
            raise LookupError(f"{dim!r} has no coordinate, so its points are addressed by index.")
        index = point_index(np.asarray(await coord.getitem(...)), point, nearest=False)
    if not 0 <= index < size:
        raise LookupError(f"Index {index} is outside {dim!r}, which has {size} points.")
    return index


async def _map_axes(
    root: zarr.AsyncGroup,
    level: int,
    grid: Mapping[str, Any],
    factor: int,
) -> tuple[MapAxis | None, MapAxis]:
    """The drawn axes, labelled by each block's mean coordinate, or a HEALPix block's first cell."""
    dims, sizes = list(grid["dims"]), [int(s) for s in grid["sizes"]]
    if grid["kind"] == GridKind.HEALPIX.value:
        return None, MapAxis(dims[0], sizes[0], factor, list(range(0, sizes[0], factor)), None)
    axes = []
    for dim, size in zip(dims, sizes, strict=True):
        coord = await coordinate_array(root, f"{level}/{dim}")
        assert coord is not None
        values = coordinate_labels(np.asarray(await coord.getitem(...)))
        axes.append(MapAxis(dim, size, factor, values, text(coord.attrs.get("units"))))
    return axes[0], axes[1]


__all__ = [
    "FINEST_WIDTH",
    "LAYOUT",
    "MAX_COMBINATIONS",
    "MapAxis",
    "OverviewMap",
    "build_cost",
    "factors",
    "open_store",
    "read_map",
    "write",
]
