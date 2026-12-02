"""A chart's sources, read with the caller's own credential.

A pinned source is read by the platform's long read, which runs the engine the publish runs.
A same-Book source is not on the platform before its Book is published, so it is read from a local file.
"""

import io
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

import pandas as pd

from bookshelf._charts.local import LocalSource, read_local
from bookshelf._charts.values import LONG_X, LONG_Y, ChartValuesError, Reader, derive_values

if TYPE_CHECKING:
    from bookshelf._facade import Bookshelf

# A same-Book source has no edition before it is published, so a local render names its Book this.
DRAFT_BOOK = "draft"


def _escaped(value: str) -> str:
    """A filter value as the long read's ``in`` list takes it, with its own commas escaped."""
    return value.replace("\\", "\\\\").replace(",", "\\,")


def long_read_params(
    source: Mapping[str, Any], filters: Mapping[str, list[str]]
) -> dict[str, str] | None:
    """The ``/data`` query that reads one filter set of *source* as the publish reads it.

    Returns None when the filter set's years leave nothing to read.
    """
    params = {"$shape": "long"}
    for column, values in sorted(filters.items()):
        if column != LONG_X and values:
            params[f"{column}.in"] = ",".join(_escaped(str(value)) for value in values)
    window = source.get("years") or {}
    low, high = window.get("min"), window.get("max")
    if filters.get(LONG_X):
        # The long read takes either listed years or a window, so the window is applied here.
        years = [
            int(year)
            for year in filters[LONG_X]
            if (low is None or int(year) >= low) and (high is None or int(year) <= high)
        ]
        if not years:
            return None
        params["$year"] = ",".join(str(year) for year in years)
    else:
        if low is not None:
            params["$year.min"] = str(low)
        if high is not None:
            params["$year.max"] = str(high)
    if source.get("topN") is not None:
        params["$top_n"] = str(source["topN"])
    return params


@dataclass
class PinnedReads:
    """Reads pinned sources through the platform, remembering each read so a redraw repeats none."""

    shelf: "Bookshelf"
    _reads: dict[tuple[str, tuple[tuple[str, str], ...]], pd.DataFrame] = field(
        default_factory=dict
    )
    _placements: dict[tuple[str, str, int, str], str] = field(default_factory=dict)

    def tracking_id(self, source: Mapping[str, Any]) -> str:
        """The tracking id of the entry a pinned source names, checked against its ``trackingId``."""
        key = (source["volume"], source["version"], int(source["edition"]), source["resource"])
        if key not in self._placements:
            book = self.shelf.book(source["volume"], source["version"], edition=key[2])
            self._placements[key] = str(book[source["resource"]].tracking_id)
        tracking_id = self._placements[key]
        wanted = source.get("trackingId")
        if wanted is not None and wanted.lower() != tracking_id.lower():
            raise ChartValuesError(
                f"Source '{source['id']}' names trackingId {wanted}, "
                f"but {key[0]} {key[1]} e{key[2]:03} '{key[3]}' places {tracking_id}"
            )
        return tracking_id

    def read(self, source: Mapping[str, Any], filters: Mapping[str, list[str]]) -> pd.DataFrame:
        """One filter set of a pinned source, as long rows."""
        tracking_id = self.tracking_id(source)
        params = long_read_params(source, filters)
        if params is None:
            return pd.DataFrame(
                {LONG_X: pd.Series(dtype="Int64"), LONG_Y: pd.Series(dtype="Float64")}
            )
        key = (tracking_id, tuple(sorted(params.items())))
        if key not in self._reads:
            payload = self.shelf._client.query_resource_data(
                tracking_id, format="parquet", filters=params
            )
            content = getattr(payload, "content", b"")
            self._reads[key] = pd.read_parquet(io.BytesIO(content), dtype_backend="numpy_nullable")
        return self._reads[key].copy()


@dataclass(frozen=True)
class ChartSources:
    """Where a chart's sources are read from, and how its values name the chart's own Book."""

    siblings: Mapping[str, LocalSource]
    pinned: PinnedReads | None = None
    volume: str = ""
    book: str = DRAFT_BOOK

    def readers(self, master: Mapping[str, Any]) -> dict[str, Reader]:
        """A reader for each source of *master*, keyed by source id."""
        readers: dict[str, Reader] = {}
        for source in master["sources"]:
            if "volume" in source:
                if self.pinned is None:
                    raise ChartValuesError(
                        f"Source '{source['id']}' is pinned to {source['volume']}, "
                        "which needs a Bookshelf deployment to read it from"
                    )
                readers[source["id"]] = self.pinned.read
                continue
            sibling = self.siblings.get(source["resource"])
            if sibling is None:
                raise ChartValuesError(
                    f"Source '{source['id']}' names '{source['resource']}' in the chart's own Book, "
                    f"and no local file holds it. Pass --data {source['resource']}=PATH, "
                    "or --bundle naming the recorded bundle that holds it."
                )
            readers[source["id"]] = partial(read_local, sibling)
        return readers

    def origins(self, master: Mapping[str, Any]) -> dict[str, dict[str, str]]:
        """The five origin columns each source's rows carry, keyed by source id."""
        origins = {}
        for source in master["sources"]:
            if "volume" in source:
                volume, book = source["volume"], f"{source['version']}_e{int(source['edition']):03}"
            else:
                volume, book = self.volume, self.book
            origins[source["id"]] = {
                "source_volume": volume,
                "source_book": book,
                "source_resource": source["resource"],
                "source_id": source["id"],
                "source_panel": source.get("panel", ""),
            }
        return origins

    def values(self, master: Mapping[str, Any]) -> pd.DataFrame:
        """The chart's values, as its publish would write them."""
        return derive_values(master, self.readers(master), self.origins(master))


__all__ = ["DRAFT_BOOK", "ChartSources", "PinnedReads", "long_read_params"]
