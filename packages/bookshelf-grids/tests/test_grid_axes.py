"""Axis detection reads time, the horizontal grid, units and extra dimensions off a dataset."""

import grid_samples as samples
import numpy as np
import pytest
import xarray as xr

from bookshelf_grids.axes import ExtraDimension, GridKind, detect_axes


def test_a_regular_grid_has_time_and_rectilinear_lat_lon() -> None:
    axes = detect_axes(samples.regular())

    assert axes.time == "time"
    assert axes.grid is not None
    assert axes.grid.kind is GridKind.RECTILINEAR
    assert (axes.grid.latitude, axes.grid.longitude) == ("lat", "lon")
    assert axes.grid.dims == ("lat", "lon")
    assert axes.units == {"hdd": "degC day"}
    assert axes.extra == ()


def test_two_dimensional_auxiliary_lat_lon_is_curvilinear() -> None:
    axes = detect_axes(samples.curvilinear())

    assert axes.grid is not None
    assert axes.grid.kind is GridKind.CURVILINEAR
    assert (axes.grid.latitude, axes.grid.longitude) == ("nav_lat", "nav_lon")
    assert axes.grid.dims == ("y", "x")
    assert axes.extra == ()


def test_lat_lon_sharing_one_dimension_is_unstructured() -> None:
    ds = xr.Dataset(
        {"tas": (("time", "site"), np.zeros((2, 3)), {"units": "K"})},
        coords={
            "time": samples.TIME,
            "lat": ("site", [1.0, 2.0, 3.0], {"axis": "Y"}),
            "lon": ("site", [4.0, 5.0, 6.0], {"axis": "X"}),
        },
    )

    grid = detect_axes(ds).grid

    assert grid is not None
    assert grid.kind is GridKind.UNSTRUCTURED
    assert grid.dims == ("site",)


def test_healpix_cells_are_a_grid_without_lat_lon() -> None:
    axes = detect_axes(samples.healpix())

    assert axes.grid is not None
    assert axes.grid.kind is GridKind.HEALPIX
    assert axes.grid.dims == ("cell",)
    assert (axes.grid.latitude, axes.grid.longitude) == (None, None)


def test_a_cell_dimension_without_healpix_attributes_is_no_grid() -> None:
    ds = samples.healpix()
    ds.attrs = {}

    assert detect_axes(ds).grid is None


def test_healpix_attributes_may_sit_on_the_cell_coordinate() -> None:
    ds = samples.healpix()
    ds["cell"].attrs = dict(ds.attrs)
    ds.attrs = {}

    grid = detect_axes(ds).grid

    assert grid is not None
    assert grid.kind is GridKind.HEALPIX


@pytest.mark.parametrize(
    "attrs",
    [{"axis": "T"}, {"standard_name": "time"}, {"units": "days since 1850-01-01"}],
)
def test_time_is_found_by_any_cf_marker(attrs: dict[str, str]) -> None:
    ds = samples.regular().drop_vars("time")
    ds = ds.rename({"time": "t"}).assign_coords(t=("t", [0.0, 31.0], attrs))

    assert detect_axes(ds).time == "t"


def test_time_units_kept_in_the_encoding_still_count() -> None:
    """Decoding moves the units into the encoding, so a decoded time is still found."""
    ds = xr.decode_cf(
        samples.regular()
        .drop_vars("time")
        .assign_coords(time=("time", [0, 31], {"units": "days since 2020-01-01"}))
    )

    assert detect_axes(ds).time == "time"


@pytest.mark.parametrize(
    "attrs",
    [
        {"units": "days since 2020-99-99"},
        {"units": "days since 2020-01-01", "calendar": "not-a-calendar"},
    ],
)
def test_time_units_that_do_not_decode_are_not_time(attrs: dict[str, str]) -> None:
    ds = samples.regular().drop_vars("time")
    ds = ds.rename({"time": "t"}).assign_coords(t=("t", [0.0, 31.0], attrs))

    assert detect_axes(ds).time is None


def test_a_dimension_named_time_with_plain_numbers_is_not_time() -> None:
    ds = samples.regular().assign_coords(time=("time", [1, 2]))

    assert detect_axes(ds).time is None


def test_no_time_and_no_grid_are_reported_as_absent() -> None:
    assert detect_axes(samples.without_time()).time is None
    assert detect_axes(samples.without_grid()).grid is None


def test_a_variable_without_units_reads_as_none() -> None:
    assert detect_axes(samples.with_unitless_variable()).units["count"] is None


def test_bounds_and_grid_mappings_are_not_data_variables() -> None:
    ds = samples.regular()
    ds["lat"].attrs["bounds"] = "lat_bnds"
    ds["lat_bnds"] = (("lat", "nv"), np.zeros((2, 2)))
    ds["hdd"].attrs["grid_mapping"] = "crs"
    ds["crs"] = ((), 0)

    axes = detect_axes(ds)

    assert set(axes.units) == {"hdd"}
    assert axes.extra == ()


def test_a_bounds_dimension_is_not_an_extra_dimension() -> None:
    axes = detect_axes(samples.with_bounds())

    assert axes.extra == ()
    assert set(axes.units) == {"hdd"}


def test_a_dimension_a_data_variable_also_uses_stays_extra() -> None:
    ds = samples.with_bounds()
    ds["spread"] = (("time", "lat", "lon", "nv"), np.zeros((2, 2, 3, 2)), {"units": "K"})

    assert detect_axes(ds).extra == (ExtraDimension(name="nv", size=2, labelled=False),)


def test_an_extra_scenario_dimension_is_labelled() -> None:
    axes = detect_axes(samples.with_scenario())

    assert axes.extra == (ExtraDimension(name="scenario", size=2, labelled=True),)
