"""``bookshelf charts values`` and ``preview``: the rows a publish would write, and a draft posted on Bookshelf."""

import gzip
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pandas as pd
import pytest
from typer.testing import CliRunner

from bookshelf._cli import app
from bookshelf._cli import charts as charts_cli
from bookshelf._cli._runtime import EXIT_INVALID_BUNDLE, EXIT_OK, EXIT_USAGE
from bookshelf._core.client import BookshelfClient
from bookshelf._facade import Bookshelf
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


@pytest.fixture
def chart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "warming-data.csv").write_text(WIDE)
    path = tmp_path / "warming.json"
    path.write_text(json.dumps(CHART))
    return path


def _values(*args: str) -> tuple[int, str, str]:
    result = runner.invoke(app, ["charts", "values", *args])
    return result.exit_code, result.stdout, result.stderr


def test_values_writes_the_csv_and_parquet_the_publish_would(chart: Path) -> None:
    code, stdout, stderr = _values(
        str(chart), "--data", "warming-data=warming-data.csv", "--out", "out", "--json"
    )

    assert code == EXIT_OK, stderr
    assert json.loads(stdout) == {
        "rows": 4,
        "values_csv": "out/warming.values.csv",
        "values_parquet": "out/warming.values.parquet",
    }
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


def test_values_names_the_volume_given_for_same_book_rows(chart: Path) -> None:
    code, _, stderr = _values(
        str(chart), "--data", "warming-data=warming-data.csv", "--volume", "ar6"
    )
    assert code == EXIT_OK, stderr
    values = pd.read_csv("warming.values.csv")
    assert values["source_volume"].unique().tolist() == ["ar6"]


def test_values_reads_a_same_book_source_from_the_recorded_bundle(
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

    code, _, stderr = _values(str(chart))

    assert code == EXIT_OK, stderr
    values = pd.read_csv("warming.values.csv")
    assert values[["source_volume", "source_book"]].drop_duplicates().values.tolist() == [
        ["my-dataset", "draft"]
    ]
    assert len(values) == 4


def test_values_reads_a_recorded_compressed_csv_source(chart: Path) -> None:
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

    code, _, stderr = _values(str(chart))

    assert code == EXIT_OK, stderr
    assert len(pd.read_csv("warming.values.csv")) == 4


def test_values_reads_a_given_file_in_place_of_an_unreadable_recorded_one(chart: Path) -> None:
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

    code, _, stderr = _values(str(chart), "--data", "warming-data=warming-data.csv")

    assert code == EXIT_OK, stderr
    assert pd.read_csv("warming.values.csv")["source_volume"].unique().tolist() == ["my-dataset"]


def test_values_names_the_missing_same_book_file(chart: Path) -> None:
    code, _, stderr = _values(str(chart))
    assert code == EXIT_INVALID_BUNDLE
    assert "--data warming-data=PATH" in stderr


def test_values_refuses_a_bundle_the_platform_would(chart: Path) -> None:
    chart.write_text(json.dumps({"version": 1, "sources": []}))
    code, _, stderr = _values(str(chart))
    assert code == EXIT_INVALID_BUNDLE
    assert "exactly one of 'spec'" in stderr


def test_a_malformed_data_option_is_a_usage_error(chart: Path) -> None:
    code, _, stderr = _values(str(chart), "--data", "warming-data")
    assert code == EXIT_USAGE
    assert "NAME=PATH" in stderr


API_URL = "https://bookshelf.test"


class _Drafts:
    """The platform's preview draft routes, remembering what each request carried."""

    def __init__(self, *, problems: list[str] | None = None, refusal: int | None = None) -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.problems = problems or []
        self.refusal = refusal
        self.revision = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request.method, request.url.path, body))
        if request.method == "PUT" and self.refusal is not None:
            return httpx.Response(self.refusal, json={"title": "Refused", "status": self.refusal})
        self.revision = 1 if request.method == "POST" else self.revision + 1
        draft_id = "d1" if request.method == "PUT" else f"d{len(self.requests)}"
        return httpx.Response(
            201 if request.method == "POST" else 200,
            json={
                "id": draft_id,
                "url": f"/charts/preview/{draft_id}",
                "revision": self.revision,
                "expires_at": "2026-12-12T00:00:00Z",
                "problems": self.problems,
            },
        )


@pytest.fixture
def drafts(monkeypatch: pytest.MonkeyPatch) -> _Drafts:
    routes = _Drafts()
    monkeypatch.setattr(
        charts_cli,
        "Bookshelf",
        lambda url: Bookshelf(url, auth=None, transport=httpx.MockTransport(routes.handle)),
    )
    monkeypatch.setenv("BOOKSHELF_URL", API_URL)
    return routes


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    urls: list[str] = []
    monkeypatch.setattr(charts_cli.webbrowser, "open", urls.append)
    return urls


def _preview(*args: str) -> tuple[int, str, str]:
    result = runner.invoke(app, ["charts", "preview", *args])
    return result.exit_code, result.stdout, result.stderr


def test_preview_posts_the_chart_with_its_rows_and_opens_the_draft_page(
    chart: Path, drafts: _Drafts, opened: list[str]
) -> None:
    code, stdout, stderr = _preview(str(chart), "--data", "warming-data=warming-data.csv")

    assert code == EXIT_OK, stderr
    [(method, path, body)] = drafts.requests
    assert (method, path) == ("POST", "/v1/explorer/charts/preview")
    assert {key: value for key, value in body.items() if key != "rows"} == CHART
    assert body["rows"] == {
        "warming": [
            {"year": 2000, "value": 1.0, "scenario": "ssp1"},
            {"year": 2001, "value": 2.0, "scenario": "ssp1"},
            {"year": 2000, "value": 3.0, "scenario": "ssp2"},
            {"year": 2001, "value": 4.0, "scenario": "ssp2"},
        ]
    }
    assert stdout.strip() == f"{API_URL}/charts/preview/d1"
    assert opened == [f"{API_URL}/charts/preview/d1"]
    assert "Sign in to Bookshelf" in stderr


def test_preview_reports_the_schema_problems_the_platform_found(
    chart: Path, drafts: _Drafts, opened: list[str]
) -> None:
    drafts.problems = ["spec.series: not a list"]
    code, _, stderr = _preview(str(chart), "--data", "warming-data=warming-data.csv", "--no-open")
    assert code == EXIT_OK, stderr
    assert "spec.series: not a list" in stderr
    assert opened == []


def test_preview_refuses_more_rows_than_a_draft_holds(
    chart: Path, drafts: _Drafts, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bookshelf._charts.draft.MAX_DRAFT_ROWS", 3)
    code, _, stderr = _preview(str(chart), "--data", "warming-data=warming-data.csv")
    assert code == EXIT_INVALID_BUNDLE
    assert "at most 3" in stderr
    assert drafts.requests == []


def _watch(chart: Path, monkeypatch: pytest.MonkeyPatch, edits: list[Any]) -> None:
    """Drive --watch through *edits*, one per poll, then stop as Ctrl-C would."""
    stamp = 1_000_000_000

    def sleep(_: float) -> None:
        nonlocal stamp
        if not edits:
            raise KeyboardInterrupt
        edit = edits.pop(0)
        if edit is not None:
            chart.write_text(edit if isinstance(edit, str) else json.dumps(edit))
            stamp += 1_000_000_000
            os.utime(chart, ns=(stamp, stamp))

    monkeypatch.setattr("bookshelf._charts.draft.time", SimpleNamespace(sleep=sleep))


def test_watch_replaces_the_draft_under_the_same_id_on_each_change(
    chart: Path, drafts: _Drafts, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    edited = {**CHART, "spec": {**CHART["spec"], "title": "Warming"}}
    _watch(chart, monkeypatch, [None, edited])

    code, stdout, stderr = _preview(
        str(chart), "--watch", "--data", "warming-data=warming-data.csv"
    )

    assert code == EXIT_OK, stderr
    assert [(method, path) for method, path, _ in drafts.requests] == [
        ("POST", "/v1/explorer/charts/preview"),
        ("PUT", "/v1/explorer/charts/preview/d1"),
    ]
    assert drafts.requests[1][2]["spec"]["title"] == "Warming"
    assert stdout.strip() == f"{API_URL}/charts/preview/d1"
    assert opened == [f"{API_URL}/charts/preview/d1"]
    assert "Posted revision 2." in stderr


def test_watch_reports_a_broken_edit_and_posts_the_next_good_one(
    chart: Path, drafts: _Drafts, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _watch(chart, monkeypatch, ["{not json", CHART])

    code, _, stderr = _preview(
        str(chart), "--watch", "--no-open", "--data", "warming-data=warming-data.csv"
    )

    assert code == EXIT_OK, stderr
    assert "must be JSON" in stderr
    assert "Waiting for the next change." in stderr
    assert [method for method, _, _ in drafts.requests] == ["POST", "PUT"]


def test_watch_outlives_a_save_that_breaks_the_spec(
    chart: Path, drafts: _Drafts, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    half_written = {**CHART, "spec": {"version": 2, "y": "value"}}
    _watch(chart, monkeypatch, [half_written, CHART])

    code, _, stderr = _preview(
        str(chart), "--watch", "--no-open", "--data", "warming-data=warming-data.csv"
    )

    assert code == EXIT_OK, stderr
    assert "Waiting for the next change." in stderr
    assert [method for method, _, _ in drafts.requests] == ["POST", "PUT"]


@pytest.mark.parametrize("refusal", [404, 403], ids=["expired", "posted by another sign-in"])
def test_watch_posts_a_new_draft_when_the_old_one_cannot_be_replaced(
    chart: Path,
    drafts: _Drafts,
    opened: list[str],
    monkeypatch: pytest.MonkeyPatch,
    refusal: int,
) -> None:
    drafts.refusal = refusal
    _watch(chart, monkeypatch, [{**CHART, "spec": {**CHART["spec"], "title": "Later"}}])

    code, stdout, stderr = _preview(
        str(chart), "--watch", "--json", "--data", "warming-data=warming-data.csv"
    )

    assert code == EXIT_OK, stderr
    assert [(method, path) for method, path, _ in drafts.requests] == [
        ("POST", "/v1/explorer/charts/preview"),
        ("PUT", "/v1/explorer/charts/preview/d1"),
        ("POST", "/v1/explorer/charts/preview"),
    ]
    assert [body["spec"].get("title") for _, _, body in drafts.requests] == [None, "Later", "Later"]
    pages = [json.loads(line)["page"] for line in stdout.splitlines()]
    assert pages == [f"{API_URL}/charts/preview/d1", f"{API_URL}/charts/preview/d3"]
    assert opened == pages


def test_preview_local_does_not_take_json(chart: Path) -> None:
    code, _, stderr = _preview(str(chart), "--local", "--json")
    assert code == EXIT_USAGE
    assert "--json" in stderr


@pytest.mark.parametrize(
    ("bundle", "message"),
    [
        ({**CHART, "spec": {"version": 2, "y": "value"}}, "must name its 'x' and 'y'"),
        (
            {
                "version": 1,
                "figure": {"version": 2, "panels": [{"id": "a", "spec": CHART["spec"]}]},
                "sources": [{"id": "warming", "resource": "warming-data", "panel": "b"}],
            },
            "one of a",
        ),
    ],
    ids=["a spec without x", "an unknown panel"],
)
def test_preview_refuses_a_bundle_it_cannot_draw(
    chart: Path, drafts: _Drafts, bundle: dict[str, Any], message: str
) -> None:
    chart.write_text(json.dumps(bundle))
    code, _, stderr = _preview(str(chart), "--data", "warming-data=warming-data.csv")
    assert code == EXIT_INVALID_BUNDLE
    assert message in stderr
    assert drafts.requests == []
