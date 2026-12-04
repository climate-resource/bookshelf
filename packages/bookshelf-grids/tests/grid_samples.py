"""Small in-memory datasets, one per grid shape the rule must tell apart."""

import numpy as np
import pandas as pd
import xarray as xr

TIME = pd.date_range("2020-01-01", periods=2, freq="MS")
LAT = ("lat", [-10.0, 10.0], {"standard_name": "latitude", "units": "degrees_north"})
LON = ("lon", [100.0, 110.0, 120.0], {"standard_name": "longitude", "units": "degrees_east"})


def regular() -> xr.Dataset:
    return xr.Dataset(
        {"hdd": (("time", "lat", "lon"), np.zeros((2, 2, 3)), {"units": "degC day"})},
        coords={"time": TIME, "lat": LAT, "lon": LON},
    )


def curvilinear() -> xr.Dataset:
    lat = np.array([[-10.0, -10.5, -11.0], [10.0, 10.5, 11.0]])
    lon = np.array([[100.0, 110.0, 120.0], [101.0, 111.0, 121.0]])
    return xr.Dataset(
        {"tas": (("time", "y", "x"), np.zeros((2, 2, 3)), {"units": "K"})},
        coords={
            "time": TIME,
            "nav_lat": (("y", "x"), lat, {"units": "degrees_north"}),
            "nav_lon": (("y", "x"), lon, {"units": "degrees_east"}),
        },
    )


def healpix() -> xr.Dataset:
    """A HEALPix slice the way rdm writes one: a ``cell`` dimension and two dataset attributes."""
    return xr.Dataset(
        {"tas": (("time", "cell"), np.zeros((2, 12)), {"units": "K"})},
        coords={"time": TIME, "cell": np.arange(12)},
        attrs={"healpix_nside": 1, "healpix_order": "nested"},
    )


def without_time() -> xr.Dataset:
    return regular().isel(time=0, drop=True)


def without_grid() -> xr.Dataset:
    return xr.Dataset(
        {"hdd": (("time", "region"), np.zeros((2, 2)), {"units": "degC day"})},
        coords={"time": TIME, "region": ["AUS", "NZL"]},
    )


def with_unitless_variable() -> xr.Dataset:
    ds = regular()
    ds["count"] = (("time", "lat", "lon"), np.zeros((2, 2, 3)))
    return ds


def with_scenario() -> xr.Dataset:
    return xr.Dataset(
        {
            "hdd": (
                ("scenario", "time", "lat", "lon"),
                np.zeros((2, 2, 2, 3)),
                {"units": "degC day"},
            )
        },
        coords={"scenario": ["ssp126", "ssp585"], "time": TIME, "lat": LAT, "lon": LON},
    )


def with_bounds() -> xr.Dataset:
    """Cell bounds the way CF files carry them, on a shared ``nv`` dimension."""
    ds = regular()
    for name in ("time", "lat", "lon"):
        ds[name].attrs["bounds"] = f"{name}_bnds"
        ds[f"{name}_bnds"] = ((name, "nv"), np.zeros((ds.sizes[name], 2)))
    return ds
