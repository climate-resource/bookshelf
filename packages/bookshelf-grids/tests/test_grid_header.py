"""The grid header lists or summarises each coordinate and states the extent and time range."""

import json

import grid_samples
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from bookshelf_grids import header
from bookshelf_grids.header import MAX_LISTED_VALUES, build_header


def _coordinates(header: dict) -> dict[str, dict]:
    return {c["dimension"]: c for c in header["coordinates"]}


def test_a_regular_grid_names_each_dimension_by_kind() -> None:
    header = build_header(grid_samples.with_scenario())

    kinds = {dim: c["kind"] for dim, c in _coordinates(header).items()}

    assert kinds == {"scenario": "label", "time": "time", "lat": "latitude", "lon": "longitude"}


def test_short_coordinates_are_listed_whole() -> None:
    coords = _coordinates(build_header(grid_samples.with_scenario()))

    assert coords["scenario"]["values"] == ["ssp126", "ssp585"]
    assert coords["time"]["values"] == ["2020-01-01T00:00:00", "2020-02-01T00:00:00"]
    assert coords["lon"]["values"] == [100.0, 110.0, 120.0]
    assert coords["lon"]["step"] == 10.0
    assert coords["time"]["step"] == 31 * 86400


def test_a_long_coordinate_is_summarised_by_first_last_and_step() -> None:
    size = MAX_LISTED_VALUES + 1
    ds = xr.Dataset(
        {"t": (("level",), np.zeros(size), {"units": "K"})},
        coords={"level": ("level", np.arange(size) * 2.5, {"units": "hPa"})},
    )

    level = _coordinates(build_header(ds))["level"]

    assert level["kind"] == "numeric"
    assert level["values"] == []
    assert (level["first"], level["last"], level["step"]) == (0.0, 2500.0, 2.5)
    assert level["size"] == size
    assert level["units"] == "hPa"


def test_a_dimension_without_a_coordinate_is_an_index() -> None:
    ds = grid_samples.regular()
    ds["member"] = (("ens",), np.zeros(4))

    ens = _coordinates(build_header(ds))["ens"]

    assert ens == {
        "dimension": "ens",
        "kind": "index",
        "size": 4,
        "units": None,
        "values": [],
        "first": 0,
        "last": 3,
        "step": 1,
        "default": None,
        "default_index": None,
    }


def test_curvilinear_and_healpix_dimensions_are_horizontal() -> None:
    curvilinear = _coordinates(build_header(grid_samples.curvilinear()))
    healpix = _coordinates(build_header(grid_samples.healpix()))

    assert curvilinear["y"]["kind"] == curvilinear["x"]["kind"] == "horizontal"
    assert healpix["cell"]["kind"] == "horizontal"


def test_the_extent_spans_latitude_and_longitude() -> None:
    assert build_header(grid_samples.regular())["extent"] == {
        "south": -10.0,
        "north": 10.0,
        "west": 100.0,
        "east": 120.0,
    }
    assert build_header(grid_samples.curvilinear())["extent"] == {
        "south": -11.0,
        "north": 11.0,
        "west": 100.0,
        "east": 121.0,
    }


def test_healpix_has_no_extent() -> None:
    assert build_header(grid_samples.healpix())["extent"] is None


def test_the_time_range_spans_the_time_coordinate() -> None:
    ds = grid_samples.regular().isel(time=[1, 0])

    assert build_header(ds)["time_range"] == {
        "start": "2020-01-01T00:00:00",
        "end": "2020-02-01T00:00:00",
    }


def test_a_file_without_time_has_no_time_range() -> None:
    assert build_header(grid_samples.without_time())["time_range"] is None


def test_defaults_land_on_their_dimension() -> None:
    header = build_header(grid_samples.with_scenario(), {"scenario": "ssp585", "absent": 1})

    coords = _coordinates(header)

    assert coords["scenario"]["default"] == "ssp585"
    assert coords["time"]["default"] is None


def test_the_header_is_json() -> None:
    ds = grid_samples.with_bounds()
    ds.attrs["history"] = "x" * 5000
    ds["lat"].attrs["valid_range"] = np.array([-90.0, 90.0])
    ds = ds.assign_coords(time=pd.date_range("2020-01-01", periods=2, freq="MS"))

    header = json.loads(json.dumps(build_header(ds)))

    assert len(header["attributes"]["history"]) == 2001
    variables = {v["name"]: v for v in header["variables"]}
    assert variables["lat"]["attributes"]["valid_range"] == [-90.0, 90.0]
    assert variables["hdd"]["shape"] == [2, 2, 3]
    assert variables["hdd"]["dtype"] == "float64"
    assert variables["hdd"]["units"] == "degC day"


def test_the_extent_is_the_same_scanned_in_small_blocks(monkeypatch) -> None:  # noqa: ANN001
    import bookshelf_grids.header as module

    ds = grid_samples.curvilinear()
    ds["nav_lat"][0, 0] = np.nan
    whole = build_header(ds)["extent"]
    monkeypatch.setattr(module, "SCAN_BLOCK_POINTS", 1)

    assert build_header(ds)["extent"] == whole
    assert whole["north"] == 11.0


def test_a_default_names_its_point_by_label_or_nearest_value() -> None:
    size = MAX_LISTED_VALUES + 5
    # Uneven steps, so counting from the first interval would land elsewhere.
    levels = np.cumsum(np.arange(size, dtype="float64"))
    ds = grid_samples.with_scenario()
    ds = ds.assign_coords(level=("level", levels, {"units": "hPa"}))
    ds["depth"] = (("level",), np.zeros(size), {"units": "m"})
    defaults = {
        "scenario": "ssp585",
        "time": "2020-01-20",
        "level": float(levels[1002]) + 0.4,
        "lat": "absent",
    }

    coords = _coordinates(build_header(ds, defaults))

    assert coords["scenario"]["default_index"] == 1
    assert coords["time"]["default_index"] == 1
    assert coords["level"]["default_index"] == 1002
    assert coords["lat"]["default_index"] is None
    assert coords["lon"]["default_index"] is None


def test_a_default_resolves_the_same_scanned_in_small_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ds = grid_samples.with_scenario()
    defaults = {"scenario": "ssp5", "time": "2020-01-20"}
    whole = _coordinates(build_header(ds, defaults))

    monkeypatch.setattr(header, "SCAN_BLOCK_POINTS", 1)
    blocked = _coordinates(build_header(ds, defaults))

    assert [blocked[d]["default_index"] for d in defaults] == [
        whole[d]["default_index"] for d in defaults
    ]
    assert blocked["scenario"]["default_index"] == 1
