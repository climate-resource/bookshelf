"""Find the CF axes of a dataset: its time, its horizontal grid, its units and what else it spans.

Detection reports what is there and judges nothing.
A rule, such as :mod:`bookshelf_grids.rules`, decides which axes a resource type needs.
"""

import enum
import re
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
import xarray as xr

# CF units for latitude and longitude, lower-cased.
_LATITUDE_UNITS = frozenset(
    {"degrees_north", "degree_north", "degree_n", "degrees_n", "degreen", "degreesn"}
)
_LONGITUDE_UNITS = frozenset(
    {"degrees_east", "degree_east", "degree_e", "degrees_e", "degreee", "degreese"}
)

# UDUNITS time units with a reference date, such as ``days since 1850-01-01``.
_TIME_UNITS = re.compile(
    r"^\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|seconds?|secs?|s|milliseconds?|ms|"
    r"microseconds?|us|weeks?|months?|years?)\s+since\s+-?\d{1,4}-\d{1,2}-\d{1,2}",
    re.IGNORECASE,
)

# rdm marks a HEALPix grid with these, on the dataset or on the ``cell`` coordinate.
HEALPIX_DIMENSION = "cell"
HEALPIX_ATTRIBUTES = ("healpix_nside", "healpix_order")


class GridKind(enum.StrEnum):
    """How the horizontal grid is laid out.

    Attributes
    ----------
    RECTILINEAR
        One-dimensional latitude and longitude on two dimensions.
    CURVILINEAR
        Latitude and longitude that each span the same two or more dimensions.
    UNSTRUCTURED
        Latitude and longitude that share one dimension, such as a list of sites or cells.
    HEALPIX
        A HEALPix ``cell`` dimension, located by its nside and ordering.
    """

    RECTILINEAR = "rectilinear"
    CURVILINEAR = "curvilinear"
    UNSTRUCTURED = "unstructured"
    HEALPIX = "healpix"


@dataclass(frozen=True)
class HorizontalGrid:
    """The horizontal grid and the dimensions it spans.

    Attributes
    ----------
    kind
        The layout.
    dims
        The dimensions the grid spans, latitude's first.
    latitude, longitude
        The coordinate variables, ``None`` for HEALPix.
    """

    kind: GridKind
    dims: tuple[str, ...]
    latitude: str | None = None
    longitude: str | None = None


@dataclass(frozen=True)
class ExtraDimension:
    """A dimension that is neither time nor the grid, such as a scenario or a model.

    Attributes
    ----------
    labelled
        Whether a coordinate variable of the same name labels its points.
    """

    name: str
    size: int
    labelled: bool


@dataclass(frozen=True)
class GridAxes:
    """What :func:`detect_axes` found.

    Attributes
    ----------
    time
        The time dimension, ``None`` when there is none.
    grid
        The horizontal grid, ``None`` when there is none.
    units
        Each data variable's units, ``None`` when it states none.
    extra
        Every other dimension, in the dataset's order.
    """

    time: str | None
    grid: HorizontalGrid | None
    units: Mapping[str, str | None]
    extra: tuple[ExtraDimension, ...]


def detect_axes(ds: xr.Dataset) -> GridAxes:
    """Detect the CF time axis, horizontal grid, data units and extra dimensions of *ds*."""
    time = next((str(dim) for dim in ds.dims if _is_time(ds, dim)), None)
    grid = _healpix(ds) or _lat_lon(ds)
    claimed = {time, *(grid.dims if grid else ()), *_bounds_dims(ds)}
    extra = tuple(
        ExtraDimension(name=str(dim), size=int(size), labelled=dim in ds.variables)
        for dim, size in ds.sizes.items()
        if str(dim) not in claimed
    )
    return GridAxes(time=time, grid=grid, units=_data_units(ds, grid), extra=extra)


def _is_time(ds: xr.Dataset, dim: Hashable) -> bool:
    if dim not in ds.variables:
        return False
    coord = ds[dim]
    if np.issubdtype(coord.dtype, np.datetime64) or _holds_cftime(coord):
        return True
    attrs = coord.attrs
    units = attrs.get("units", coord.encoding.get("units"))
    calendar = attrs.get("calendar", coord.encoding.get("calendar", "standard"))
    return (
        str(attrs.get("axis", "")).upper() == "T"
        or attrs.get("standard_name") == "time"
        or (isinstance(units, str) and _decodes_as_time(units, str(calendar)))
    )


def _decodes_as_time(units: str, calendar: str) -> bool:
    if _TIME_UNITS.match(units) is None:
        return False
    try:
        xr.coding.times.decode_cf_datetime(np.array([0]), units, calendar)
    except Exception:
        return False
    return True


def _holds_cftime(coord: xr.DataArray) -> bool:
    """Whether *coord* holds decoded cftime dates, which a non-standard calendar decodes to."""
    if coord.dtype != object or coord.size == 0:
        return False
    first = coord[(0,) * coord.ndim].values.item()
    return type(first).__module__.split(".")[0] == "cftime"


def _healpix(ds: xr.Dataset) -> HorizontalGrid | None:
    if HEALPIX_DIMENSION not in ds.dims:
        return None
    sources: list[Mapping[Hashable, Any]] = [ds.attrs]
    if HEALPIX_DIMENSION in ds.variables:
        sources.append(ds[HEALPIX_DIMENSION].attrs)
    if not any(all(key in attrs for key in HEALPIX_ATTRIBUTES) for attrs in sources):
        return None
    return HorizontalGrid(kind=GridKind.HEALPIX, dims=(HEALPIX_DIMENSION,))


def _lat_lon(ds: xr.Dataset) -> HorizontalGrid | None:
    latitude = _find_coordinate(ds, "Y", "latitude", _LATITUDE_UNITS)
    longitude = _find_coordinate(ds, "X", "longitude", _LONGITUDE_UNITS)
    if latitude is None or longitude is None:
        return None
    lat_dims = tuple(str(d) for d in ds[latitude].dims)
    lon_dims = tuple(str(d) for d in ds[longitude].dims)
    if len(lat_dims) == 1 and len(lon_dims) == 1:
        if lat_dims == lon_dims:
            return HorizontalGrid(GridKind.UNSTRUCTURED, lat_dims, latitude, longitude)
        return HorizontalGrid(GridKind.RECTILINEAR, lat_dims + lon_dims, latitude, longitude)
    if len(lat_dims) > 1 and set(lat_dims) == set(lon_dims):
        return HorizontalGrid(GridKind.CURVILINEAR, lat_dims, latitude, longitude)
    return None


def _find_coordinate(
    ds: xr.Dataset, axis: str, standard_name: str, units: frozenset[str]
) -> str | None:
    """The first coordinate CF marks as *axis*, by its axis, standard name or units."""
    for name in ds.coords:
        attrs = ds[name].attrs
        if (
            str(attrs.get("axis", "")).upper() == axis
            or attrs.get("standard_name") == standard_name
            or str(attrs.get("units", "")).strip().lower() in units
        ):
            return str(name)
    return None


def _bounds_dims(ds: xr.Dataset) -> set[str]:
    """The dimensions only CF bounds variables use, such as ``nv`` in ``time_bnds``."""
    bounds = {
        str(value)
        for variable in ds.variables.values()
        if isinstance(value := variable.attrs.get("bounds"), str)
    }
    used_by_bounds = {str(d) for name in bounds if name in ds.variables for d in ds[name].dims}
    used_elsewhere = {
        str(d)
        for name, variable in ds.variables.items()
        if name not in bounds
        for d in variable.dims
    }
    return used_by_bounds - used_elsewhere


def _data_units(ds: xr.Dataset, grid: HorizontalGrid | None) -> dict[str, str | None]:
    """Each data variable's units, skipping the variables that only describe others."""
    describing: set[str | None] = {grid.latitude, grid.longitude} if grid else set()
    for variable in ds.variables.values():
        for key in ("bounds", "grid_mapping"):
            if isinstance(value := variable.attrs.get(key), str):
                # The extended grid_mapping form reads ``crs: lat lon``.
                describing.update(value.replace(":", " ").split())
    units: dict[str, str | None] = {}
    for name, var in ds.data_vars.items():
        if str(name) in describing:
            continue
        value = var.attrs.get("units", var.encoding.get("units"))
        units[str(name)] = str(value) if value is not None and str(value).strip() else None
    return units
