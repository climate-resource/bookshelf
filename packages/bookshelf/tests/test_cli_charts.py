"""``bookshelf charts render``: the values a publish would write, and a PNG when the extra is installed."""

import gzip
import json
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
from typer.testing import CliRunner

from bookshelf._charts.renderer import INSTALL_HINT, ChartsExtraMissingError, DrawResult
from bookshelf._cli import app
from bookshelf._cli import charts as charts_cli
from bookshelf._cli._runtime import EXIT_INVALID_BUNDLE, EXIT_OK, EXIT_USAGE
from bookshelf._core.client import BookshelfClient
from bookshelf.cache import ContentCache
from bookshelf.publisher.bundle import Bundle
from bookshelf.publisher.recording import RecordingSink

runner = CliRunner()
CHART = {
    "version": 1,
    "spec": {"version": 2, "x": "year", "y": "value", "series": ["scenario"]},
    "sources": [{"id": "warming", "resource": "warming-data"}],
}
WIDE = "scenario,secret,2000,2001\nssp1,s,1.0,2.0\nssp2,s,3.0,4.0\n"
MANIFEST_DIGEST = "sha256:e59aeb94fb9dce6b406dc574533364a8eab658b4b08f47e8ffddb0edec41dcb8"


@pytest.fixture
def chart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "warming-data.csv").write_text(WIDE)
    path = tmp_path / "warming.json"
    path.write_text(json.dumps(CHART))
    return path


def _render(*args: str) -> tuple[int, str, str]:
    result = runner.invoke(app, ["charts", "render", *args])
    return result.exit_code, result.stdout, result.stderr


def test_render_writes_the_values_and_the_image_and_names_its_renderer(
    chart: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    draw = Mock(return_value=DrawResult(status="drawn", renderer="charts-r1", png=b"\x89PNG"))
    monkeypatch.setattr(charts_cli, "draw_png", draw)

    code, stdout, stderr = _render(
        str(chart), "--data", "warming-data=warming-data.csv", "--out", "out", "--json"
    )

    assert code == EXIT_OK, stderr
    summary = json.loads(stdout)
    assert summary["png"] == "out/warming.png"
    assert Path("out/warming.png").read_bytes() == b"\x89PNG"
    values = pd.read_csv("out/warming.values.csv", keep_default_na=False)
    assert list(values.columns) == [
        "year",
        "value",
        "scenario",
        "source_volume",
        "source_book",
        "source_resource",
        "source_id",
        "source_panel",
    ]
    assert values["source_book"].unique().tolist() == ["draft"]
    assert pd.read_parquet("out/warming.values.parquet").shape == (4, 8)
    assert MANIFEST_DIGEST in stderr
    assert draw.call_args.kwargs == {"renderer": "charts-r1", "width": 1200}


def test_render_names_the_volume_given_for_same_book_rows(chart: Path) -> None:
    code, _, stderr = _render(
        str(chart), "--no-image", "--data", "warming-data=warming-data.csv", "--volume", "ar6"
    )
    assert code == EXIT_OK, stderr
    values = pd.read_csv("warming.values.csv")
    assert values["source_volume"].unique().tolist() == ["ar6"]


def test_render_without_the_extra_writes_the_values_and_says_how_to_install_it(
    chart: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        charts_cli, "draw_png", Mock(side_effect=ChartsExtraMissingError(INSTALL_HINT))
    )

    code, stdout, stderr = _render(str(chart), "--data", "warming-data=warming-data.csv")

    assert code == EXIT_USAGE
    assert "pip install 'bookshelf[charts]'" in stderr
    assert "playwright install chromium" in stderr
    assert Path("warming.values.csv").exists()
    assert "warming.values.csv" in stdout


def test_render_reads_a_same_book_source_from_the_recorded_bundle(
    chart: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = RecordingSink(
        Bundle(Path("bundle")),
        Mock(spec=BookshelfClient),
        ContentCache(Path("cache")),
        code_ref="https://example.invalid/test@0",
    )
    book = sink.draft_book("my-dataset", version="v1.0.0", license="MIT")
    book.write_chart("warming", CHART, data=pd.read_csv("warming-data.csv"))
    sink.bundle.write()

    code, _, stderr = _render(str(chart), "--no-image")

    assert code == EXIT_OK, stderr
    values = pd.read_csv("warming.values.csv")
    assert values[["source_volume", "source_book"]].drop_duplicates().values.tolist() == [
        ["my-dataset", "draft"]
    ]
    assert len(values) == 4


def test_render_reads_a_recorded_compressed_csv_source(chart: Path) -> None:
    compressed = Path("warming-data.csv.gz")
    compressed.write_bytes(gzip.compress(WIDE.encode()))
    sink = RecordingSink(
        Bundle(Path("bundle")),
        Mock(spec=BookshelfClient),
        ContentCache(Path("cache")),
        code_ref="https://example.invalid/test@0",
    )
    book = sink.draft_book("my-dataset", version="v1.0.0", license="MIT")
    book.write_chart("warming", CHART, data=compressed)
    sink.bundle.write()

    code, _, stderr = _render(str(chart), "--no-image")

    assert code == EXIT_OK, stderr
    assert len(pd.read_csv("warming.values.csv")) == 4


def test_render_reads_a_given_file_in_place_of_an_unreadable_recorded_one(chart: Path) -> None:
    sink = RecordingSink(
        Bundle(Path("bundle")),
        Mock(spec=BookshelfClient),
        ContentCache(Path("cache")),
        code_ref="https://example.invalid/test@0",
    )
    book = sink.draft_book("my-dataset", version="v1.0.0", license="MIT")
    book.write_chart("warming", CHART, data=pd.read_csv("warming-data.csv"))
    sink.bundle.write()
    for recorded in Path("bundle/resources").glob("*.parquet"):
        recorded.write_bytes(b"not parquet")

    code, _, stderr = _render(str(chart), "--no-image", "--data", "warming-data=warming-data.csv")

    assert code == EXIT_OK, stderr
    assert pd.read_csv("warming.values.csv")["source_volume"].unique().tolist() == ["my-dataset"]


def test_render_names_the_missing_same_book_file(chart: Path) -> None:
    code, _, stderr = _render(str(chart), "--no-image")
    assert code == EXIT_INVALID_BUNDLE
    assert "--data warming-data=PATH" in stderr


def test_render_refuses_a_bundle_the_platform_would(chart: Path) -> None:
    chart.write_text(json.dumps({"version": 1, "sources": []}))
    code, _, stderr = _render(str(chart), "--no-image")
    assert code == EXIT_INVALID_BUNDLE
    assert "exactly one of 'spec'" in stderr


def test_a_malformed_data_option_is_a_usage_error(chart: Path) -> None:
    code, _, stderr = _render(str(chart), "--no-image", "--data", "warming-data")
    assert code == EXIT_USAGE
    assert "NAME=PATH" in stderr
