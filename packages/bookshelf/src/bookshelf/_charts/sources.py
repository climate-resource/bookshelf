"""A chart's sources, read with the caller's own credential.

A pinned source is read by the platform's long read, which runs the engine the publish runs.
A same-Book source is not on the platform before its Book is published, so it is read from a local file.
"""

import io
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING, Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from bookshelf._charts.local import LocalSource, arrow_frame, read_local
from bookshelf._charts.values import LONG_X, ChartValuesError, Reader, derive_values, drawn_sources
from bookshelf._consume.selection import in_list_value
from bookshelf._core import errors

if TYPE_CHECKING:
    from bookshelf._facade import Bookshelf

# Reads a preview session keeps, so a redraw repeats none while its memory stays bounded.
READ_CACHE_BYTES = 256 * 1024 * 1024
# A same-Book source has no edition before it is published, so a local render names its Book this.
DRAFT_BOOK = "draft"


def long_read_params(
    source: Mapping[str, Any], filters: Mapping[str, list[str]]
) -> dict[str, str] | None:
    """The ``/data`` query that reads one filter set of *source* as the publish reads it.

    Returns None when the filter set's years leave nothing to read.
    """
    params = {"$shape": "long"}
    for column, values in sorted(filters.items()):
        if column != LONG_X and values:
            params[f"{column}.in"] = ",".join(in_list_value(value) for value in values)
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
    max_bytes: int = READ_CACHE_BYTES
    _reads: OrderedDict[tuple[str, tuple[tuple[str, str], ...]], pd.DataFrame] = field(
        default_factory=OrderedDict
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
                f"it names trackingId {wanted}, but {_placement(source)} places {tracking_id}"
            )
        return tracking_id

    def read(self, source: Mapping[str, Any], filters: Mapping[str, list[str]]) -> pd.DataFrame:
        """One filter set of a pinned source, as long rows."""
        try:
            tracking_id = self.tracking_id(source)
            params = long_read_params(source, filters)
            if params is None:
                return arrow_frame(pa.table({LONG_X: pa.array([], pa.int64())}))
            key = (tracking_id, tuple(sorted(params.items())))
            if key in self._reads:
                self._reads.move_to_end(key)
                return self._reads[key].copy()
            payload = self.shelf._client.query_resource_data(
                tracking_id, format="parquet", filters=params
            )
            content = getattr(payload, "content", b"")
            frame = arrow_frame(pq.read_table(io.BytesIO(content)))
        except _SOURCE_PROBLEMS as exc:
            # The platform's answer about one source, so it is reported against that source.
            raise ChartValuesError(f"{_placement(source)}: {exc}") from exc
        self._remember(key, frame)
        return frame.copy()

    def _remember(self, key: tuple[str, tuple[tuple[str, str], ...]], frame: pd.DataFrame) -> None:
        """Keep a read, dropping the least recently used ones past :attr:`max_bytes`."""
        self._reads[key] = frame
        while len(self._reads) > 1 and self._held() > self.max_bytes:
            self._reads.popitem(last=False)

    def _held(self) -> int:
        return sum(int(frame.memory_usage(deep=True).sum()) for frame in self._reads.values())


# What the platform answers about a source a caller may read, rather than about the caller.
_SOURCE_PROBLEMS = (errors.NotFoundError, errors.RequestValidationError, errors.ConflictError)


def _placement(source: Mapping[str, Any]) -> str:
    return (
        f"{source['volume']} {source['version']} e{int(source['edition']):03} "
        f"'{source['resource']}'"
    )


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

    def drawn(self, master: Mapping[str, Any]) -> dict[str, pd.DataFrame]:
        """Each source's rows as the chart draws them, keyed by source id."""
        return drawn_sources(master, self.readers(master))

    def values(self, master: Mapping[str, Any]) -> pd.DataFrame:
        """The chart's values, as its publish would write them."""
        return derive_values(master, self.readers(master), self.origins(master))


__all__ = ["DRAFT_BOOK", "ChartSources", "PinnedReads", "long_read_params"]
