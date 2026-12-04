"""The ``grid-overview`` layout averages blocks by area, and a map reads the level that fits."""

import asyncio
import math
from pathlib import Path

import grid_samples
import numpy as np
import pandas as pd
import pytest
import xarray as xr
import zarr
from zarr.storage import LocalStore

from bookshelf_grids import overview
from bookshelf_grids.overview import OverviewMap

TIME = pd.date_range("2000-01-01", periods=2, freq="D")


def _rectilinear(lat: int, lon: int, values: np.ndarray | None = None) -> xr.Dataset:
    data = values if values is not None else np.zeros((2, lat, lon), dtype="f4")
    return xr.Dataset(
        {"tas": (("time", "lat", "lon"), data, {"units": "K"})},
        coords={
            "time": TIME,
            "lat": ("lat", np.linspace(-89.5, 89.5, lat), {"units": "degrees_north"}),
            "lon": ("lon", np.linspace(-179.5, 179.5, lon), {"units": "degrees_east"}),
        },
    )


def _healpix(nside: int, order: str = "nested") -> xr.Dataset:
    cells = 12 * nside * nside
    values = np.random.default_rng(1).random((2, cells))
    return xr.Dataset(
        {"tas": (("time", "cell"), values, {"units": "K"})},
        coords={"time": TIME, "cell": np.arange(cells)},
        attrs={"healpix_nside": nside, "healpix_order": order},
    )


def _map(root: Path, variable: str, width: int, at: dict[str, int | str]) -> OverviewMap | None:
    async def read() -> OverviewMap | None:
        group = await overview.open_store(LocalStore(root, read_only=True))
        return await overview.read_map(group, variable, width=width, at=at)

    return asyncio.run(read())


def test_the_finest_level_is_about_720_wide_and_each_after_halves() -> None:
    assert overview.factors(_rectilinear(4, 2880)) == [4, 8, 16, 32]
    assert overview.factors(_rectilinear(4, 360)) == [1, 2, 4]
    assert overview.factors(_rectilinear(4, 20)) == [1]


def test_a_block_is_weighted_by_cell_area(tmp_path: Path) -> None:
    values = np.stack([np.ones((2, 128)), np.full((2, 128), 3.0)], axis=1).astype("f4")
    ds = _rectilinear(2, 128, values)
    ds = ds.assign_coords(lat=("lat", [0.0, 60.0], {"units": "degrees_north"}))
    overview.write(ds, tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=64, at={})

    assert found is not None and found.values.shape == (1, 64)
    # cos(60) is a half, so the northern row counts half as much.
    assert np.allclose(found.values, (1.0 + 0.5 * 3.0) / 1.5)


def test_a_missing_cell_is_left_out_of_its_block(tmp_path: Path) -> None:
    values = np.ones((2, 128, 256), dtype="f4")
    values[:, :2, :2] = np.nan
    values[:, 0, 2] = 5.0
    overview.write(_rectilinear(128, 256, values), tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=128, at={})

    assert found is not None and found.x.factor == 2
    assert np.isnan(found.values[0, 0])
    assert found.values[0, 1] > 1.0
    assert np.all(found.values[1:] == 1.0)


def test_a_map_reads_the_finest_level_that_fits(tmp_path: Path) -> None:
    overview.write(_rectilinear(180, 360), tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=200, at={"time": "2000-01-02T00:00:00"})

    assert found is not None
    assert found.level == 1 and found.values.shape == (90, 180)
    assert found.x.size == 360 and found.x.factor == 2
    assert found.selection == (("time", 2, 1, "2000-01-02T00:00:00"),)


def test_past_64_combinations_only_the_default_is_stored(tmp_path: Path) -> None:
    ds = grid_samples.with_scenario()
    ds = xr.concat([ds] * 40, dim="member").assign_coords(member=np.arange(40))
    overview.write(ds, tmp_path / "o", defaults={"scenario": 1, "member": 7})

    stored = _map(tmp_path / "o", "hdd", width=360, at={"scenario": "ssp585", "member": 7})
    absent = _map(tmp_path / "o", "hdd", width=360, at={"scenario": 0, "member": 7})

    assert stored is not None
    assert {d: i for d, _, i, _ in stored.selection} == {
        "time": 0,
        "member": 7,
        "scenario": 1,
    }
    assert absent is None


def test_up_to_64_combinations_are_all_stored(tmp_path: Path) -> None:
    overview.write(grid_samples.with_scenario(), tmp_path / "o")

    assert _map(tmp_path / "o", "hdd", width=360, at={"scenario": 0}) is not None
    assert _map(tmp_path / "o", "hdd", width=360, at={"scenario": 1}) is not None


def test_a_nested_healpix_level_averages_each_cells_children(tmp_path: Path) -> None:
    ds = _healpix(16)
    assert overview.factors(ds) == [1, 4, 16]
    overview.write(ds, tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=200, at={"time": 1})

    assert found is not None and found.y is None
    assert found.x.factor == 16 and found.values.shape == (1, 192)
    expected = ds["tas"].values[1].reshape(-1, 16).mean(axis=1)
    assert np.allclose(found.values[0], expected, rtol=1e-6)


def test_ring_healpix_and_curvilinear_grids_get_no_levels(tmp_path: Path) -> None:
    for name, ds in (("ring", _healpix(4, "ring")), ("curvilinear", grid_samples.curvilinear())):
        assert overview.factors(ds) == []
        assert overview.write(ds, tmp_path / name) == []
        assert _map(tmp_path / name, "tas", width=360, at={}) is None


def test_the_build_holds_a_step_and_a_shard_per_level() -> None:
    ds = _rectilinear(720, 1440)

    cost = overview.build_cost(ds)

    assert cost < 256 * 1024**2
    assert cost >= 720 * 1440 * 8
    assert math.isfinite(cost)


def test_a_tall_grid_is_bounded_along_its_longer_axis(tmp_path: Path) -> None:
    ds = _rectilinear(1440, 64)
    assert overview.factors(ds) == [2, 4, 8, 16]
    overview.write(ds, tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=360, at={})

    assert found is not None and max(found.values.shape) <= 360


def test_irregular_spacing_weights_each_cell_by_its_area(tmp_path: Path) -> None:
    # Two narrow columns and one three times as wide, all at the equator.
    values = np.tile(np.array([1.0, 1.0, 4.0], dtype="f4"), (2, 64, 1))
    values = np.concatenate([values] * 43, axis=2)[:, :, :128]
    lon = np.cumsum(np.tile([1.0, 1.0, 3.0], 43))[:128]
    ds = _rectilinear(64, 128, values).assign_coords(
        lon=("lon", lon, {"units": "degrees_east"}),
        lat=("lat", np.linspace(-0.5, 0.5, 64), {"units": "degrees_north"}),
    )
    overview.write(ds, tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=64, at={})

    assert found is not None and found.x.factor == 2
    # The first block pairs a narrow column of 1 with a narrow one, the second a narrow 1 and a wide 4.
    assert found.values[0, 0] == pytest.approx(1.0)
    assert found.values[0, 1] > 2.5


def test_an_unlabelled_dimension_keeps_its_size_when_only_its_default_is_stored(
    tmp_path: Path,
) -> None:
    ds = _rectilinear(4, 8)
    ds = xr.concat([ds] * 100, dim="member")
    overview.write(ds, tmp_path / "o")

    stored = _map(tmp_path / "o", "tas", width=360, at={})
    absent = _map(tmp_path / "o", "tas", width=360, at={"member": 7})

    assert stored is not None
    assert ("member", 100, 0, 0) in stored.selection
    assert absent is None


def test_a_grid_across_the_seam_keeps_equal_widths(tmp_path: Path) -> None:
    values = np.ones((2, 64, 128), dtype="f4")
    values[:, :, 1::2] = 3.0
    lon = (np.arange(128) * 2.0 + 100.0 + 180.0) % 360.0 - 180.0
    ds = _rectilinear(64, 128, values).assign_coords(lon=("lon", lon, {"units": "degrees_east"}))
    overview.write(ds, tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=64, at={})

    assert found is not None
    assert np.allclose(found.values, 2.0)


def test_a_block_across_the_seam_is_labelled_at_the_seam(tmp_path: Path) -> None:
    lon = (np.arange(128) * 2.0 + 99.0 + 180.0) % 360.0 - 180.0
    ds = _rectilinear(64, 128).assign_coords(lon=("lon", lon, {"units": "degrees_east"}))
    overview.write(ds, tmp_path / "o")

    found = _map(tmp_path / "o", "tas", width=64, at={})

    assert found is not None
    labels = np.asarray(found.x.values, dtype="float64")
    assert np.allclose(np.diff(np.degrees(np.unwrap(np.radians(labels)))), 4.0)
    assert labels.min() >= -180.0 and labels.max() < 180.0


def test_a_store_without_recorded_sizes_leaves_the_map_to_the_file(tmp_path: Path) -> None:
    ds = xr.concat([_rectilinear(4, 8)] * 3, dim="member")
    overview.write(ds, tmp_path / "o")
    group = zarr.open_group(LocalStore(tmp_path / "o"), mode="r+")
    attrs = dict(group.attrs)
    del attrs["sizes"]
    group.attrs.put(attrs)
    overview.consolidate(LocalStore(tmp_path / "o"))

    assert _map(tmp_path / "o", "tas", width=360, at={"member": 1}) is None
