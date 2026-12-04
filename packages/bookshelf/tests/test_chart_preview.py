"""``bookshelf charts preview`` serves a page that redraws a chart, driven here over HTTP without a browser."""

import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pandas as pd
import pytest

from bookshelf._charts.local import LocalSource
from bookshelf._charts.preview import ChartPayload, serve
from bookshelf._charts.sources import ChartSources

CHART = {
    "version": 1,
    "spec": {"version": 2, "x": "year", "y": "value", "series": ["scenario"]},
    "sources": [{"id": "warming", "resource": "fig2-data"}],
}
SOURCES = ChartSources(
    {"fig2-data": LocalSource(pd.DataFrame({"scenario": ["ssp1"], "2000": [1.0], "2001": [2.0]}))}
)


def _write(path: Path, chart: Any, *, stamp: int) -> None:
    path.write_text(chart if isinstance(chart, str) else json.dumps(chart))
    # Two writes inside one clock tick would read as unchanged.
    os.utime(path, ns=(stamp, stamp))


@pytest.fixture
def chart_file(tmp_path: Path) -> Path:
    path = tmp_path / "warming.json"
    _write(path, CHART, stamp=1_000_000_000)
    return path


def _client(payload: ChartPayload) -> Iterator[httpx.Client]:
    server = serve(payload, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=server.url) as client:
            yield client
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def watched(chart_file: Path) -> Iterator[httpx.Client]:
    yield from _client(ChartPayload(chart_file, SOURCES.values, watch=True))


def test_the_page_is_the_renderer_bundle_polling_its_payload(watched: httpx.Client) -> None:
    page = watched.get("")
    assert page.status_code == 200
    assert "window.drawChart" in page.text
    assert 'fetch("payload"' in page.text
    assert "connect-src 'self'" in page.headers["content-security-policy"]


def test_the_payload_holds_the_chart_and_the_values_its_publish_would_write(
    watched: httpx.Client,
) -> None:
    payload = watched.get("payload").json()
    assert payload["resource"] == CHART
    assert payload["renderer"] == "charts-r2"
    assert [(row["year"], row["value"], row["source_id"]) for row in payload["rows"]] == [
        (2000, 1.0, "warming"),
        (2001, 2.0, "warming"),
    ]


def test_an_unchanged_file_answers_not_modified_and_an_edit_redraws(
    watched: httpx.Client, chart_file: Path
) -> None:
    first = watched.get("payload")
    etag = first.headers["etag"]
    assert watched.get("payload", headers={"If-None-Match": etag}).status_code == 304

    edited = {**CHART, "sources": [{**CHART["sources"][0], "years": {"min": 2001}}]}  # type: ignore[dict-item]
    _write(chart_file, edited, stamp=2_000_000_000)
    second = watched.get("payload", headers={"If-None-Match": etag})
    assert second.status_code == 200
    assert [row["year"] for row in second.json()["rows"]] == [2001]


def test_a_half_written_file_shows_its_error(watched: httpx.Client, chart_file: Path) -> None:
    _write(chart_file, '{"version": 1, "spec":', stamp=3_000_000_000)
    assert (
        watched.get("payload")
        .json()["error"]
        .startswith("warming.json: a chart bundle must be JSON")
    )


def test_a_request_addressed_to_another_name_is_refused(watched: httpx.Client) -> None:
    response = watched.get("payload", headers={"Host": "attacker.example"})
    assert response.status_code == 403
    assert watched.get("elsewhere").status_code == 404


def test_the_payload_without_the_runs_secret_path_is_not_found(chart_file: Path) -> None:
    server = serve(ChartPayload(chart_file, SOURCES.values), port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        root = f"http://127.0.0.1:{server.server_address[1]}"
        assert httpx.get(f"{root}/payload").status_code == 404
        assert httpx.get(f"{root}/").status_code == 404
        assert httpx.get(f"{root}/wrong-token/payload").status_code == 404
        assert httpx.get(f"{server.url}payload").status_code == 200
        assert len(server.token) >= 22
    finally:
        server.shutdown()
        server.server_close()


def test_the_page_carries_the_renderer_the_chart_needs(watched: httpx.Client) -> None:
    assert 'latest.renderer !== "charts-r2"' in watched.get("").text


def test_without_watch_the_first_drawing_stays(chart_file: Path) -> None:
    for client in _client(ChartPayload(chart_file, SOURCES.values, watch=False)):
        first = client.get("payload").json()
        _write(chart_file, {**CHART, "version": 1, "sources": []}, stamp=4_000_000_000)
        assert client.get("payload").json() == first


def test_a_failed_source_is_tried_again_without_an_edit(
    chart_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bookshelf._charts import preview

    monkeypatch.setattr(preview, "RETRY_SECONDS", 0.0)
    outcomes = [RuntimeError("the platform is down"), None]

    def values(master: Any) -> pd.DataFrame:
        failure = outcomes.pop(0)
        if failure is not None:
            raise failure
        return SOURCES.values(master)

    payload = ChartPayload(chart_file, values)
    assert "the platform is down" in json.loads(payload.current()[1])["error"]
    assert json.loads(payload.current()[1])["renderer"] == "charts-r2"
    assert outcomes == []


def test_a_payload_that_cannot_be_encoded_is_an_error_payload(chart_file: Path) -> None:
    def values(master: Any) -> pd.DataFrame:
        return pd.DataFrame({"year": [2000], "value": [1.0], "at": [object()]})

    body = json.loads(ChartPayload(chart_file, values).current()[1])
    assert body["error"].startswith("warming.json: ")


def test_the_page_clears_a_server_outage_once_the_server_answers(watched: httpx.Client) -> None:
    page = watched.get("").text
    assert "stopped = true" in page
    assert "} else if (stopped) {" in page
