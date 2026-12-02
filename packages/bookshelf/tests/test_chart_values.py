"""A chart's values, derived locally as the platform derives them at publish."""

import io
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from bookshelf._charts.local import LocalSource, read_local
from bookshelf._charts.values import (
    ORIGIN_COLUMNS,
    ChartValuesError,
    SourceRows,
    derive_values,
    drawn,
    drawn_fields,
    values_frame,
)

VECTORS = json.loads((Path(__file__).parent / "chart_values" / "vectors.json").read_text())


def _origin(source_id: str, panel: str = "") -> dict[str, str]:
    return {
        "source_volume": "primap",
        "source_book": "v2.7_e005",
        "source_resource": "by_region",
        "source_id": source_id,
        "source_panel": panel,
    }


def _sibling(vector: dict[str, Any]) -> LocalSource:
    if "csv" in vector:
        return LocalSource.from_csv(io.BytesIO(vector["csv"].encode()))
    sibling = vector["sibling"]
    return LocalSource(pd.DataFrame(sibling["columns"]), type=sibling["type"])


def _derive(vector: dict[str, Any]) -> pd.DataFrame:
    master = vector["chart"]
    sibling = _sibling(vector)

    def read(source: dict[str, Any], filters: dict[str, list[str]]) -> pd.DataFrame:
        return read_local(sibling, source, filters)

    origins = {
        source["id"]: {
            "source_volume": "<volume>",
            "source_book": "<book>",
            "source_resource": source["resource"],
            "source_id": source["id"],
            "source_panel": source.get("panel", ""),
        }
        for source in master["sources"]
    }
    return derive_values(master, {source["id"]: read for source in master["sources"]}, origins)


@pytest.mark.parametrize("vector", VECTORS, ids=[vector["name"] for vector in VECTORS])
def test_local_values_match_the_platforms_publish(vector: dict[str, Any]) -> None:
    if "error" in vector:
        with pytest.raises(ChartValuesError) as raised:
            _derive(vector)
        assert str(raised.value) == vector["error"]
        return
    frame = _derive(vector)
    assert list(frame.columns) == vector["columns"]
    rows = [
        [None if pd.isna(value) else value for value in row]
        for row in frame.astype(object).itertuples(index=False)
    ]
    assert rows == vector["rows"]


def test_a_single_chart_draws_its_axes_series_and_row_matched_fields() -> None:
    spec = {
        "version": 2,
        "x": "year",
        "y": {"field": "value"},
        "series": ["scenario", "combine:place"],
        "combine": {"combine:place": ["region", "country"]},
        "layers": [
            {"mark": "line", "where": {"category": "M.0.EL"}},
            {"mark": "range", "across": "member", "low": {"field": "p05"}, "high": "max"},
            {"mark": "errorBar", "y": {"low": {"field": "lo"}, "high": {"field": "hi"}}},
        ],
        "encodings": [{"dimension": "scenario", "channel": "color", "where": {"gas": "co2"}}],
        "overrides": [{"match": {"model": "magicc"}, "style": {}}],
        "annotations": [
            {"type": "stripes", "where": {"kind": "obs"}, "value": "anomaly"},
            {"type": "label", "series": {"scenario": "ssp1"}},
            {
                "type": "summary",
                "bars": [{"label": "a", "where": {"set": "b"}, "mid": {"field": "median"}}],
                "bands": [{"low": {"field": "q1"}, "high": {"field": "q3"}, "where": {"z": "1"}}],
            },
        ],
        "selects": [{"dimension": "unit", "options": [{"value": "Mt", "label": "Mt"}]}],
        "highlight": {"dimension": "country", "keep": [{"region": "World"}]},
        "y2": {"field": "share"},
    }
    resource = {"version": 1, "spec": spec, "sources": [{"id": "a", "resource": "r"}]}
    assert drawn_fields(resource, "a") == {
        "year",
        "value",
        "share",
        "scenario",
        "region",
        "country",
        "category",
        "member",
        "p05",
        "lo",
        "hi",
        "kind",
        "anomaly",
        "set",
        "median",
        "q1",
        "q3",
        "z",
        "unit",
        "gas",
        "model",
    }


def test_a_panel_source_draws_its_panel_or_inset_and_the_figure_selects() -> None:
    panel = {"version": 1, "x": "year", "y": "value", "series": ["scenario"]}
    resource = {
        "version": 1,
        "figure": {
            "version": 1,
            "selects": [{"dimension": "model", "options": []}],
            "panels": [
                {"id": "main", "spec": panel, "inset": {"spec": {**panel, "series": ["member"]}}}
            ],
        },
        "sources": [
            {"id": "warming", "resource": "r", "panel": "main"},
            {"id": "warming-recent", "resource": "r", "panel": "main.inset"},
        ],
    }
    assert drawn_fields(resource, "warming") == {"year", "value", "scenario", "model"}
    assert drawn_fields(resource, "warming-recent") == {"year", "value", "member", "model"}


def _rows(origin_id: str, **columns: list[Any]) -> SourceRows:
    return SourceRows(origin=_origin(origin_id), frame=pd.DataFrame(columns))


def test_values_are_laid_out_axes_first_then_dimensions_then_origin() -> None:
    frame = values_frame(
        [
            _rows("b", year=[2001, 2000], value=[2.0, 1.0], scenario=["ssp1", "ssp1"]),
            _rows("a", year=[2000], value=[5], region=["World"]),
        ],
        x="year",
        y="value",
    )
    assert list(frame.columns) == ["year", "value", "region", "scenario", *ORIGIN_COLUMNS]
    assert frame["source_id"].tolist() == ["b", "b", "a"]
    assert frame["year"].tolist() == [2000, 2001, 2000]
    assert str(frame["value"].dtype) == "Float64"


def test_a_drawn_column_with_a_reserved_name_is_refused() -> None:
    with pytest.raises(ChartValuesError, match="'source_id'"):
        values_frame([_rows("a", year=[2000], value=[1.0], source_id=["x"])], x="year", y="value")


@pytest.mark.parametrize(
    ("column", "options", "kept"),
    [
        (pd.array([True, None, False], dtype="boolean"), ["false"], [False]),
        (pd.array([True, None, False], dtype="boolean"), ["true", "false"], [True, False]),
        (
            pd.array([1e20, 1.5, 2.0, None], dtype="Float64"),
            ["100000000000000000000", "1.5", "2"],
            [1e20, 1.5, 2.0],
        ),
    ],
    ids=["null boolean is no option", "both booleans", "whole and large floats"],
)
def test_select_options_compare_as_the_charts_package_writes_values(
    column: Any, options: list[str], kept: list[Any]
) -> None:
    frame = pd.DataFrame(
        {"year": [2000] * len(column), "value": [1.0] * len(column), "tier": column}
    )
    selects = [{"dimension": "tier", "options": [{"value": value} for value in options]}]
    assert drawn(frame, {"year", "value", "tier"}, selects)["tier"].tolist() == kept


def test_the_row_budget_refuses_a_source_that_passes_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from bookshelf._charts import values

    monkeypatch.setattr(values, "MAX_VALUES_ROWS", 7)
    vector = next(vector for vector in VECTORS if vector["name"] == "projects-to-drawn-columns")
    master = {
        **vector["chart"],
        "sources": [{"id": "a", "resource": "r"}, {"id": "b", "resource": "r"}],
    }
    sibling = _sibling(vector)

    def read(source: dict[str, Any], filters: dict[str, list[str]]) -> pd.DataFrame:
        return read_local(sibling, source, filters)

    origins = {source["id"]: _origin(source["id"]) for source in master["sources"]}
    with pytest.raises(ChartValuesError, match="Source 'b' takes the chart past 7 rows"):
        derive_values(master, {"a": read, "b": read}, origins)


def test_two_columns_holding_one_year_are_refused() -> None:
    sibling = LocalSource(
        pd.DataFrame({"scenario": ["a"], "2000-01-01": [1.0], "2000-07-01": [2.0]})
    )
    with pytest.raises(ChartValuesError, match="both hold year 2000"):
        read_local(sibling, {"id": "a"}, {})
