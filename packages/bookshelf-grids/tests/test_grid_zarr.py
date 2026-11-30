"""The ``grid-zarr`` layout writes long-in-time chunks, and reads a cell's history from one of them."""

import asyncio
from pathlib import Path
from typing import Any

import grid_samples
import numpy as np
import pandas as pd
import pytest
import xarray as xr
import zarr
from zarr.storage import LocalStore

from bookshelf_grids import zarr_layout
from bookshelf_grids.zarr_layout import CellSeries


class _RecordingStore(LocalStore):
    """A local store that remembers each key it was asked for."""

    def __init__(self, root: Path) -> None:
        super().__init__(root, read_only=True)
        self.keys: list[str] = []

    async def get(self, key: str, prototype: Any, byte_range: Any = None) -> Any:  # noqa: ANN401
        self.keys.append(key)
        return await super().get(key, prototype, byte_range)


def _series(root: Path, variable: str, at: dict[str, int | str]) -> CellSeries:
    async def read() -> CellSeries:
        group = await zarr_layout.open_store(LocalStore(root, read_only=True))
        return await zarr_layout.read_cell_series(group, variable, at)

    return asyncio.run(read())


def test_a_chunk_holds_every_step_of_a_tile_at_one_extra_point() -> None:
    chunks, shards = zarr_layout.chunking([100, 3, 180, 360], 1, 4)

    assert chunks[:2] == (100, 1)
    assert shards[:2] == (100, 1)
    assert 100 * chunks[2] * chunks[3] * 4 <= zarr_layout.CHUNK_BYTES
    assert all(s % c == 0 for s, c in zip(shards[2:], chunks[2:], strict=True))
    assert 100 * shards[2] * shards[3] * 4 <= zarr_layout.SHARD_BYTES


def test_a_history_longer_than_a_chunk_still_gets_one_cell() -> None:
    chunks, _ = zarr_layout.chunking([10_000_000, 4, 4], 0, 8)

    assert chunks == (10_000_000, 1, 1)


def test_the_store_round_trips_every_served_variable(tmp_path: Path) -> None:
    ds = grid_samples.with_scenario()
    ds["hdd"][:] = np.arange(24.0).reshape(2, 2, 2, 3)

    assert zarr_layout.write(ds, tmp_path / "z") == ["hdd"]

    stored = zarr.open_group(LocalStore(tmp_path / "z", read_only=True), mode="r")
    assert stored["hdd"].metadata.dimension_names == ("time", "scenario", "lat", "lon")
    assert np.array_equal(stored["hdd"][:], ds["hdd"].transpose("time", "scenario", ...).values)
    assert stored.attrs["grid"] == {"kind": "rectilinear", "dims": ["lat", "lon"]}


def test_a_dataset_without_a_served_variable_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="No variable"):
        zarr_layout.write(grid_samples.without_time(), tmp_path / "z")


def test_a_cell_is_read_by_label_nearest_on_the_grid(tmp_path: Path) -> None:
    ds = grid_samples.with_scenario()
    ds["hdd"][:] = np.arange(24.0).reshape(2, 2, 2, 3)
    zarr_layout.write(ds, tmp_path / "z")

    series = _series(tmp_path / "z", "hdd", {"scenario": "ssp585", "lat": "9.0", "lon": "118"})

    expected = ds["hdd"].sel(scenario="ssp585").isel(lat=1, lon=2).values
    assert series.years == (2020,)
    assert series.values == (float(expected.mean()),)
    assert series.aggregation == "annual-mean"
    assert series.selection == (
        ("scenario", 2, 1, "ssp585"),
        ("lat", 2, 1, 10.0),
        ("lon", 3, 2, 120.0),
    )


def test_a_label_off_the_grid_matches_nothing_off_it(tmp_path: Path) -> None:
    zarr_layout.write(grid_samples.with_scenario(), tmp_path / "z")

    with pytest.raises(LookupError, match="ssp999"):
        _series(tmp_path / "z", "hdd", {"scenario": "ssp999"})
    with pytest.raises(LookupError, match="outside"):
        _series(tmp_path / "z", "hdd", {"lat": 5})
    with pytest.raises(KeyError):
        _series(tmp_path / "z", "hdd", {"depth": 0})


def test_a_cell_read_touches_one_chunk_of_the_variable(tmp_path: Path) -> None:
    times = pd.date_range("2000-01-01", periods=4, freq="YS")
    ds = xr.Dataset(
        {
            "tas": (
                ("time", "lat", "lon"),
                np.random.default_rng(0).random((4, 64, 64)),
                {"units": "K"},
            )
        },
        coords={
            "time": times,
            "lat": ("lat", np.linspace(-80, 80, 64), {"units": "degrees_north"}),
            "lon": ("lon", np.linspace(0, 350, 64), {"units": "degrees_east"}),
        },
    )
    zarr_layout.write(ds, tmp_path / "z")
    store = _RecordingStore(tmp_path / "z")

    async def read() -> CellSeries:
        group = await zarr_layout.open_store(store)
        return await zarr_layout.read_cell_series(group, "tas", {"lat": 40, "lon": 7})

    series = asyncio.run(read())

    assert series.values == tuple(ds["tas"].isel(lat=40, lon=7).values.tolist())
    assert series.aggregation is None
    assert len({key for key in store.keys if key.startswith("tas/")}) == 1


def test_yearly_steps_keep_their_values_and_order() -> None:
    times = np.array(["2002-01-01", "2000-01-01", "2001-01-01"], dtype="datetime64[ns]")

    series = zarr_layout.cell_series("v", {}, times, np.array([2.0, 0.0, np.nan]), ())

    assert series.years == (2000, 2001, 2002)
    assert series.values == (0.0, None, 2.0)


def test_undecoded_times_have_no_years() -> None:
    with pytest.raises(LookupError, match="decode"):
        zarr_layout.cell_series("v", {}, np.array([0.0, 1.0]), np.array([1.0, 2.0]), ())


def test_a_healpix_store_keeps_its_cells(tmp_path: Path) -> None:
    zarr_layout.write(grid_samples.healpix(), tmp_path / "z")

    series = _series(tmp_path / "z", "tas", {"cell": 11})

    assert series.selection == (("cell", 12, 11, 11),)


def test_a_packed_coordinate_is_stored_as_its_labels(tmp_path: Path) -> None:
    ds = grid_samples.with_scenario()
    ds["lon"].encoding.update(scale_factor=0.1, dtype="int16")
    zarr_layout.write(ds, tmp_path / "z")

    stored = zarr.open_group(LocalStore(tmp_path / "z", read_only=True), mode="r")

    assert np.array_equal(stored["lon"][:], ds["lon"].values)
    assert _series(tmp_path / "z", "hdd", {"lon": "120"}).selection[-1] == ("lon", 3, 2, 120.0)
