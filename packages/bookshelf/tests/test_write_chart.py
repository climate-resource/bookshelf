"""``book.write_chart`` registers a ``chart`` resource, and with ``data=`` the timeseries it draws from."""

import json
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pandas as pd
import pytest

from bookshelf._charts.bundle import ChartBundleError
from bookshelf._core.client import BookshelfClient
from bookshelf._produce.books import DraftBook
from bookshelf.cache import ContentCache
from bookshelf.publisher.bundle import Bundle
from bookshelf.publisher.recording import RecordingSink

SPEC = {"version": 2, "x": "year", "y": "value", "series": ["scenario"]}
CHART = {"version": 1, "spec": SPEC, "sources": [{"id": "warming", "resource": "warming-data"}]}
FIGURE = {
    "version": 1,
    "figure": {"version": 1, "panels": [{"id": "left", "spec": {**SPEC, "version": 1}}]},
    "sources": [{"id": "warming", "resource": "warming-data", "panel": "left"}],
}
WIDE = pd.DataFrame({"scenario": ["ssp1", "ssp2"], "2000": [1.0, 3.0], "2001": [2.0, 4.0]})


def _book(bundle: Bundle, cache: Path) -> DraftBook:
    sink = RecordingSink(bundle, Mock(spec=BookshelfClient), ContentCache(cache))
    return sink.draft_book("my-dataset", version="v1.0.0", license="MIT")


@pytest.mark.parametrize("chart", [CHART, FIGURE], ids=["single chart", "multi-panel chart"])
def test_a_chart_records_its_data_as_a_timeseries_it_names(
    tmp_path: Path, chart: dict[str, object]
) -> None:
    bundle = Bundle(tmp_path / "bundle")
    book = _book(bundle, tmp_path / "cache")

    book.write_chart("warming", chart, data=WIDE)
    book.publish()

    values, recorded = bundle.manifest.resources
    assert (values.name, values.type, values.format) == ("warming-data", "timeseries", "parquet")
    assert (recorded.name, recorded.type, recorded.format) == ("warming", "chart", "json")
    assert recorded.used == ["warming-data"]
    assert json.loads(bundle.resource_bytes(recorded)) == chart
    assert [entry.name for entry in bundle.require_framing().entries] == ["warming-data", "warming"]
    bundle.validate()


def test_a_chart_file_is_recorded_as_written(tmp_path: Path) -> None:
    path = tmp_path / "warming.json"
    path.write_text(json.dumps(CHART, indent=2))
    bundle = Bundle(tmp_path / "bundle")
    book = _book(bundle, tmp_path / "cache")

    book.write_chart("warming", path)

    (recorded,) = bundle.manifest.resources
    assert bundle.resource_bytes(recorded) == path.read_bytes()


def test_data_the_chart_does_not_name_records_nothing(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "bundle")
    book = _book(bundle, tmp_path / "cache")
    chart = {**CHART, "sources": [{"id": "warming", "resource": "elsewhere"}]}

    with pytest.raises(ValueError, match="names no source 'warming-data'"):
        book.write_chart("warming", chart, data=WIDE)

    assert bundle.manifest.resources == []


@pytest.mark.parametrize(
    ("chart", "problem"),
    [
        ({"version": 1, "sources": []}, "exactly one of 'spec'"),
        (
            {**CHART, "sources": [{"id": "a", "resource": "r", "volume": "v", "version": "v1"}]},
            "integer 'edition'",
        ),
        ({**FIGURE, "sources": [{"id": "a", "resource": "r"}]}, "names its 'panel'"),
        ({**CHART, "sources": [{"id": "a", "resource": "r"}] * 2}, "repeated"),
    ],
    ids=["no spec or figure", "pinned without edition", "panel missing", "repeated id"],
)
def test_a_bundle_the_platform_would_refuse_records_nothing(
    tmp_path: Path, chart: dict[str, object], problem: str
) -> None:
    bundle = Bundle(tmp_path / "bundle")
    book = _book(bundle, tmp_path / "cache")

    with pytest.raises(ChartBundleError, match=problem):
        book.write_chart("warming", chart)

    assert bundle.manifest.resources == []


def test_a_live_chart_registers_with_its_data_as_an_input() -> None:
    activity = Mock()
    values, chart = Mock(tracking_id=uuid4()), Mock(tracking_id=uuid4())
    activity.register.side_effect = [values, chart]
    book = DraftBook(Mock(spec=BookshelfClient), Mock(book_id=uuid4()), activity=lambda: activity)

    book.write_chart("warming", CHART, data=WIDE, used=["raw"])

    registered = activity.register.call_args_list
    assert [call.kwargs["name"] for call in registered] == ["warming-data", "warming"]
    assert [call.kwargs["type"] for call in registered] == ["timeseries", "chart"]
    assert registered[1].kwargs["used"] == ["raw", values]


def test_a_chart_too_large_to_register_records_nothing(tmp_path: Path) -> None:
    bundle = Bundle(tmp_path / "bundle")
    book = _book(bundle, tmp_path / "cache")
    chart = {**CHART, "description": "x" * (2 * 1024 * 1024)}

    with pytest.raises(ChartBundleError, match="at most 2097152 bytes"):
        book.write_chart("warming", chart)

    assert bundle.manifest.resources == []


@pytest.mark.parametrize("source_id", [["a"], {"a": 1}, 3])
def test_a_source_id_that_is_not_text_is_a_bundle_error(tmp_path: Path, source_id: object) -> None:
    book = _book(Bundle(tmp_path / "bundle"), tmp_path / "cache")
    chart = {**CHART, "sources": [{"id": source_id, "resource": "warming-data"}]}
    with pytest.raises(ChartBundleError, match="are strings"):
        book.write_chart("warming", chart)
