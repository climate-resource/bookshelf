"""The gridded rule names each way a dataset falls short of a gridded resource."""

import grid_samples as samples
import xarray as xr

from bookshelf_grids.rules import DATA_UNITS, HORIZONTAL_GRID, TIME_AXIS, check_gridded


def _rules(ds: xr.Dataset) -> list[str]:
    return [violation.rule for violation in check_gridded(ds)]


def test_regular_curvilinear_and_healpix_grids_pass() -> None:
    assert check_gridded(samples.regular()) == []
    assert check_gridded(samples.curvilinear()) == []
    assert check_gridded(samples.healpix()) == []
    assert check_gridded(samples.with_bounds()) == []


def test_an_extra_labelled_dimension_passes() -> None:
    assert check_gridded(samples.with_scenario()) == []


def test_missing_time_breaks_the_time_rule() -> None:
    assert _rules(samples.without_time()) == [TIME_AXIS]


def test_missing_grid_breaks_the_grid_rule() -> None:
    assert _rules(samples.without_grid()) == [HORIZONTAL_GRID]


def test_a_variable_without_units_breaks_the_units_rule_by_name() -> None:
    [violation] = check_gridded(samples.with_unitless_variable())

    assert violation.rule == DATA_UNITS
    assert "'count'" in violation.message


def test_every_broken_rule_is_reported() -> None:
    ds = samples.without_grid().isel(time=0, drop=True)
    ds["hdd"].attrs = {}

    assert _rules(ds) == [TIME_AXIS, HORIZONTAL_GRID, DATA_UNITS]
