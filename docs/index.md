# Bookshelf Python SDK

The `bookshelf` package is the official Python SDK for the Bookshelf data platform.
It provides a facade
for consuming published data,
producing managed resources,
and running record and replay publishing workflows.

Bookshelf 1.0 replaces the legacy Bookshelf consumer library
and the separate `bookshelf-producer` distribution.
Code written against 0.4 can follow [Migrating from 0.4](migrating.md).

[Browse public climate datasets](https://bookshelf.climateresource.com.au/datasets)
to find available releases, citations and licences.

## Install

```bash
uv add bookshelf
```

The SDK requires Python 3.12 or newer.
It ships with pandas and PyArrow, so `as_df()` and `as_arrow()` work out of the box.
`as_polars()` uses Polars if you have it installed.
SCMRun, figure (matplotlib and seaborn) and publishing integrations are available as extras:

```bash
uv add "bookshelf[scmrun,figures,publish]"
```

## Read country emissions from PRIMAP-hist

The [PRIMAP-hist dataset](https://bookshelf.climateresource.com.au/datasets/primap-hist)
provides historical greenhouse gas emissions by country, gas and sector.
This example reads Australian emissions for 2020 to 2025 without signing in.
It pins `v2.8_e002` so later editions cannot change the result.

```python
from bookshelf import Bookshelf

with Bookshelf(auth=None) as bs:
    book = bs.book("primap-hist", "v2.8", edition=2)
    australia = book["by_country"].as_df(
        filters={"region": "AUS"}, year_min=2020, year_max=2025, server_side=True
    )
    print(australia.head())
```

The columns are years.
Check the unit, gas, sector and scenario before comparing rows.
The country-reported and third-party scenarios are alternative estimates.

Continue with [Getting started](getting_started.md),
or browse the [API reference](api/index.md).
