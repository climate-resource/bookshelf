"""Drawing in a real Chromium, run by ``make test-chromium`` after ``playwright install chromium``.

A local image promises visual parity with the platform's, not byte parity,
so these check that a drawing happens at the asked size rather than its bytes.
"""

import struct
import threading
from pathlib import Path

import pandas as pd
import pytest

from bookshelf._charts.local import LocalSource
from bookshelf._charts.preview import ChartPayload, serve
from bookshelf._charts.renderer import draw_png
from bookshelf._charts.sources import ChartSources
from bookshelf._charts.values import values_rows

pytestmark = pytest.mark.chromium

CHART = {
    "version": 1,
    "spec": {"version": 2, "x": "year", "y": "value", "series": ["scenario"]},
    "sources": [{"id": "warming", "resource": "warming-data"}],
}
SOURCES = ChartSources(
    {
        "warming-data": LocalSource(
            pd.DataFrame({"scenario": ["ssp1", "ssp2"], "2000": [1.0, 3.0], "2001": [2.0, 4.0]})
        )
    }
)


def _png_size(png: bytes) -> tuple[int, int]:
    width, height = struct.unpack(">II", png[16:24])
    return width, height


def test_a_chart_draws_as_a_png_at_the_asked_width() -> None:
    rows = values_rows(SOURCES.values(CHART))
    result = draw_png(CHART, rows, renderer="charts-r1", width=1200)
    assert result.png is not None, result.errors
    width, height = _png_size(result.png)
    assert width == 1200
    assert height > 100


def test_the_preview_page_draws_the_chart_in_a_browser(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    path = tmp_path / "warming.json"
    path.write_text(__import__("json").dumps(CHART))
    server = serve(ChartPayload(path, SOURCES.values), port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as driver:
            browser = driver.chromium.launch()
            page = browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/")
            page.wait_for_selector("#chart svg", timeout=15_000)
            browser.close()
        assert errors == []
    finally:
        server.shutdown()
        server.server_close()
