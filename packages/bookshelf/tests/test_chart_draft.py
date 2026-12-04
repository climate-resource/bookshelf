"""A chart's preview draft body: the bundle with each source's drawn rows, within the platform's caps."""

import math
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from bookshelf._charts import draft
from bookshelf._charts.draft import draft_body
from bookshelf._charts.local import LocalSource
from bookshelf._charts.sources import ChartSources
from bookshelf._charts.values import ChartValuesError

FIGURE = {
    "version": 1,
    "figure": {
        "version": 2,
        "panels": [
            {"id": "a", "spec": {"version": 2, "x": "year", "y": "value", "series": ["scenario"]}},
            {"id": "b", "spec": {"version": 2, "x": "year", "y": "value", "series": ["region"]}},
        ],
    },
    "sources": [
        {"id": "warming", "resource": "warming-data", "panel": "a"},
        {"id": "emissions", "resource": "emissions-data", "panel": "b", "years": {"min": 2001}},
    ],
}
SOURCES = ChartSources(
    {
        "warming-data": LocalSource(
            pd.DataFrame({"scenario": ["ssp1"], "unused": ["x"], "2000": [1.0], "2001": [math.nan]})
        ),
        "emissions-data": LocalSource(
            pd.DataFrame({"region": ["World"], "2000": [5.0], "2001": [6.0]})
        ),
    }
)


def test_each_source_carries_its_own_drawn_rows_without_origin_columns() -> None:
    body = draft_body(FIGURE, SOURCES.drawn(FIGURE))

    assert {key: value for key, value in body.items() if key != "rows"} == FIGURE
    assert body["rows"] == {
        "warming": [
            {"year": 2000, "value": 1.0, "scenario": "ssp1"},
            {"year": 2001, "value": None, "scenario": "ssp1"},
        ],
        "emissions": [{"year": 2001, "value": 6.0, "region": "World"}],
    }


def test_a_body_over_the_byte_cap_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(draft, "MAX_DRAFT_BYTES", 100)
    with pytest.raises(ChartValuesError, match="at most 100"):
        draft_body(FIGURE, SOURCES.drawn(FIGURE))


def test_temporal_and_decimal_cells_are_sent_as_the_platform_writes_them(tmp_path: Path) -> None:
    chart = {
        "version": 1,
        "spec": {"version": 2, "x": "year", "y": "value", "series": ["when", "amount"]},
        "sources": [{"id": "a", "resource": "r"}],
    }
    path = tmp_path / "r.parquet"
    pd.DataFrame(
        {
            "when": pd.to_datetime(["2020-01-02"]).astype("datetime64[us]"),
            "amount": [Decimal("1.5")],
            "2000": [1.0],
        }
    ).to_parquet(path)

    body = draft_body(chart, ChartSources({"r": LocalSource.from_path(path)}).drawn(chart))

    assert body["rows"]["a"] == [
        {"year": 2000, "value": 1.0, "when": "2020-01-02 00:00:00.000000", "amount": 1.5}
    ]
