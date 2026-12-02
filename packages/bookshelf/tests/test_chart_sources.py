"""A chart's pinned sources are read by the platform's long read, with the caller's credential."""

import io
import re
from typing import Any

import httpx
import pandas as pd
import pytest

from bookshelf import Bookshelf
from bookshelf._charts.local import LocalSource
from bookshelf._charts.sources import ChartSources, PinnedReads, long_read_params
from bookshelf._charts.values import ChartValuesError
from tests import _core_payloads as payloads
from tests._platform import BASE_URL, BOOKS, ENTRIES, TRACKING_ID

LONG = pd.DataFrame(
    {
        "region": ["NZL", "NZL", "AUS"],
        "scenario": ["s", "s", "s"],
        "year": [2000, 2001, 2000],
        "value": [1.0, 1.5, 3.0],
    }
)
PINNED = {
    "id": "hist",
    "volume": "primap-hist",
    "version": "v2.6",
    "edition": 1,
    "resource": "by_country",
}
SPEC = {"version": 2, "x": "year", "y": "value", "series": ["region"]}


def _parquet(frame: pd.DataFrame) -> bytes:
    buffer = io.BytesIO()
    frame.to_parquet(buffer, index=False)
    return buffer.getvalue()


@pytest.fixture
def platform() -> tuple[Bookshelf, list[httpx.Request]]:
    reads: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/books":
            return httpx.Response(200, json=BOOKS)
        if re.fullmatch(r"/v1/books/[^/]+/entries", path):
            return httpx.Response(200, json=ENTRIES)
        if path == f"/v1/resources/{TRACKING_ID}/data":
            reads.append(request)
            return httpx.Response(
                200, content=_parquet(LONG), headers={"content-type": "application/parquet"}
            )
        if path == f"/v1/resources/{TRACKING_ID}":
            return httpx.Response(200, json=payloads.RESOURCE_READ)
        return httpx.Response(404, json={"detail": f"unhandled {path}"})

    shelf = Bookshelf(BASE_URL, transport=httpx.MockTransport(handler))
    return shelf, reads


def test_a_pinned_source_reads_long_rows_one_request_per_filter_set(
    platform: tuple[Bookshelf, list[httpx.Request]],
) -> None:
    shelf, reads = platform
    source = {
        **PINNED,
        "filters": [{"region": ["NZL", "Korea, Republic of"]}, {"region": ["AUS"]}],
        "topN": 3,
        "years": {"min": 2000, "max": 2010},
    }
    master = {"version": 1, "spec": SPEC, "sources": [source]}
    frame = ChartSources({}, pinned=PinnedReads(shelf)).values(master)

    assert [dict(read.url.params.multi_items()) for read in reads] == [
        {
            "$shape": "long",
            "region.in": "NZL,Korea\\, Republic of",
            "$year.min": "2000",
            "$year.max": "2010",
            "$top_n": "3",
        },
        {
            "$shape": "long",
            "region.in": "AUS",
            "$year.min": "2000",
            "$year.max": "2010",
            "$top_n": "3",
        },
    ]
    assert reads[0].headers["accept"] == "application/parquet"
    assert frame["source_book"].unique().tolist() == ["v2.6_e001"]
    assert frame["source_volume"].unique().tolist() == ["primap-hist"]
    assert list(frame.columns)[:3] == ["year", "value", "region"]


def test_a_filter_set_reading_no_year_keeps_later_series_apart(
    platform: tuple[Bookshelf, list[httpx.Request]],
) -> None:
    shelf, reads = platform
    source = {
        **PINNED,
        "filters": [{"year": ["1990"]}, {"region": ["NZL", "AUS"]}],
        "years": {"min": 2000},
    }
    master = {"version": 1, "spec": SPEC, "sources": [source]}
    frame = ChartSources({}, pinned=PinnedReads(shelf)).values(master)
    assert len(reads) == 1
    assert sorted(zip(frame["region"], frame["year"])) == [
        ("AUS", 2000),
        ("NZL", 2000),
        ("NZL", 2001),
    ]


def test_a_source_the_platform_cannot_place_names_the_source(
    platform: tuple[Bookshelf, list[httpx.Request]],
) -> None:
    shelf, _ = platform
    master = {"version": 1, "spec": SPEC, "sources": [{**PINNED, "resource": "elsewhere"}]}
    with pytest.raises(
        ChartValuesError, match="^Source 'hist': primap-hist v2.6 e001 'elsewhere': "
    ):
        ChartSources({}, pinned=PinnedReads(shelf)).values(master)


def test_numeric_filter_values_are_written_as_the_platform_reads_them() -> None:
    params = long_read_params({"id": "a"}, {"tier": [1, 2.0, True]})  # type: ignore[list-item]
    assert params is not None
    assert params["tier.in"] == "1,2,true"


def test_the_read_cache_drops_the_least_recent_reads_past_its_bound(
    platform: tuple[Bookshelf, list[httpx.Request]],
) -> None:
    shelf, reads = platform
    pinned = PinnedReads(shelf, max_bytes=1)
    first = {**PINNED, "years": {"min": 2000}}
    second = {**PINNED, "years": {"min": 2001}}
    pinned.read(first, {})
    pinned.read(second, {})
    pinned.read(second, {})
    pinned.read(first, {})
    assert len(reads) == 3


def test_a_redraw_repeats_no_read(platform: tuple[Bookshelf, list[httpx.Request]]) -> None:
    shelf, reads = platform
    pinned = PinnedReads(shelf)
    master = {"version": 1, "spec": SPEC, "sources": [PINNED]}
    ChartSources({}, pinned=pinned).values(master)
    ChartSources({}, pinned=pinned).values({**master, "spec": {**SPEC, "series": ["scenario"]}})
    assert len(reads) == 1


def test_a_tracking_id_other_than_the_placements_is_refused(
    platform: tuple[Bookshelf, list[httpx.Request]],
) -> None:
    shelf, reads = platform
    source = {**PINNED, "trackingId": "0197a000-0000-7000-8000-0000000000ff"}
    master = {"version": 1, "spec": SPEC, "sources": [source]}
    with pytest.raises(ChartValuesError, match="names trackingId"):
        ChartSources({}, pinned=PinnedReads(shelf)).values(master)
    assert reads == []


@pytest.mark.parametrize(
    ("source", "filters", "expected"),
    [
        ({"years": {"min": 2001}}, {"year": ["2000", "2001", "2002"]}, "2001,2002"),
        ({"years": {"max": 1990}}, {"year": ["2000"]}, None),
    ],
    ids=["listed years inside the window", "no listed year inside the window"],
)
def test_listed_years_are_cut_to_the_window_before_the_read(
    source: dict[str, Any], filters: dict[str, list[str]], expected: str | None
) -> None:
    params = long_read_params({"id": "a", **source}, filters)
    if expected is None:
        assert params is None
    else:
        assert params is not None
        assert params["$year"] == expected
        assert "$year.min" not in params


def test_a_same_book_source_without_a_local_file_says_how_to_give_one() -> None:
    master = {"version": 1, "spec": SPEC, "sources": [{"id": "a", "resource": "fig2-data"}]}
    with pytest.raises(ChartValuesError, match="--data fig2-data=PATH"):
        ChartSources({}).values(master)


def test_a_same_book_source_names_the_local_book_as_a_draft() -> None:
    wide = pd.DataFrame({"region": ["World"], "2000": [1.0]})
    master = {"version": 1, "spec": SPEC, "sources": [{"id": "a", "resource": "fig2-data"}]}
    frame = ChartSources({"fig2-data": LocalSource(wide)}, volume="example").values(master)
    assert frame[["source_volume", "source_book"]].drop_duplicates().values.tolist() == [
        ["example", "draft"]
    ]
