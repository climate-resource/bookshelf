# bookshelf-grids

Axis detection, shape rules and storage layouts for gridded Bookshelf datasets.

It reads an `xarray.Dataset` and depends only on `xarray`, `numpy` and `zarr`,
so data pipelines can build the same serving views the Bookshelf platform does.

- `bookshelf_grids.axes` finds the CF time, horizontal grid, units and extra dimensions of a dataset.
- `bookshelf_grids.rules` checks a dataset has what a `gridded` resource needs.
- `bookshelf_grids.header` describes a dataset as a JSON header.
- `bookshelf_grids.zarr_layout` writes a dataset as sharded Zarr v3 and reads one cell's history back.
- `bookshelf_grids.overview` writes coarsened map levels as Zarr v3 and reads one map back.

The platform reads stores this package writes, so a change to a layout is a breaking change.

## Installation

```sh
pip install bookshelf-grids
```

It needs Python 3.12 or newer.
