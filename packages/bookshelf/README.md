# Bookshelf Python SDK

The `bookshelf` package is the official Python SDK for the Bookshelf data platform.
It provides a facade for consuming published data,
producing managed resources,
and running record and replay publishing workflows.
It also includes the `bookshelf` command line interface for authentication,
discovery,
and local cache management.

- [Documentation](https://climate-resource.github.io/bookshelf/latest/)
- [Migrating from 0.4](https://climate-resource.github.io/bookshelf/latest/migrating/)
- [Changelog](https://climate-resource.github.io/bookshelf/latest/changelog/)

## Installation

Install the SDK from PyPI:

```bash
uv add bookshelf
```

The SDK requires Python 3.12 or newer.
It ships with pandas and PyArrow, so `as_df()` and `as_arrow()` work out of the box.
`as_polars()` uses Polars if you have it installed.

Install optional integrations as needed:

```bash
uv add "bookshelf[scmrun,publish]"
```

## Consuming published data

The `bookshelf` package provides the `Bookshelf` facade.
Book coordinates resolve the latest published edition unless `edition=` pins one.
Indexing a `Book` returns a `BookEntry` with book scoped exploration helpers.

`search_volumes()` finds volumes by free text plus discovery filters,
and `volume()` resolves one, carrying the versions and editions it has published.
Both are available on either facade, and neither needs credentials for public data.

```python
from bookshelf import Bookshelf

with Bookshelf() as bs:
    found = bs.search_volumes("emissions", deprecated=False)
    volume = bs.volume("primap-hist")
    versions, latest = volume.versions, volume.latest
```

```python
with Bookshelf() as bs:
    entry = bs.book("rcmip-emissions", "v5.1.0")["magicc"]
    frame = entry.as_df(year_min=2020, year_max=2100, filters={"region": "World"})
    sample = entry.preview(year_min=2020, top_n=5, drop_constant=True)
    facets = entry.facets()
```

`as_df()` returns every selected row as pandas, using wide indexed form for timeseries resources.
The converter family also includes `as_long_df()`, `as_scmrun()`, `as_polars()`, and `as_arrow()`.
They all take the same selection:

- `filters` maps a column to a value, or to a list of alternative values.
- `year_min` and `year_max` bound an inclusive year window on a timeseries.
- `server_side=True` has the platform select, rather than the verified cached file.

`as_df()`, `as_polars()` and `as_arrow()` also take `order`,
a list of columns to sort by, each prefixed with `-` to sort descending.

The cached download is shared, so a second conversion costs no network work.
An external pointer has no cached file, so the platform selects it on every call.
An unknown filter column raises `SelectionError`, which is also a `KeyError`, on either route.

`preview()` returns a bounded `DataPreview` instead.
It adds `limit`, `top_n` and `drop_constant`, and takes `order` on dimension columns.
Its `completeness` says whether the sample holds every selected row.

Use `bs.resource(tracking_id)` for an exact machine or provenance path.
`fetch()` verifies the declared SHA256 before storing bytes in the local content cache.
`download(destination)` copies the verified file to a path you own.
`as_path()` returns the cached file itself, which the cache may evict later.

The SDK is synchronous.

## Publishing

Start with [a feedstock](https://climate-resource.github.io/bookshelf/latest/feedstock/).
See [producer and service patterns](https://climate-resource.github.io/bookshelf/latest/patterns/)
for activities, recorded bundles and service authentication.
