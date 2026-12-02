"""The vendored renderer bundle, and drawing with it through Playwright, without a browser."""

import subprocess
import sys
from importlib.resources import files
from typing import Any
from unittest.mock import Mock

import pytest

from bookshelf._charts import renderer
from bookshelf._charts.renderer import (
    CHROMIUM_HINT,
    INSTALL_HINT,
    ChartsExtraMissingError,
    RendererMismatchError,
    choose_renderer,
    describe,
    draw_png,
    manifest,
)

CHART = {
    "version": 1,
    "spec": {"version": 2, "x": "year", "y": "value", "series": ["scenario"]},
    "sources": [{"id": "a", "resource": "r"}],
}


def test_the_vendored_bundle_is_the_one_the_platform_pins() -> None:
    pinned = manifest("charts-r1")
    assert pinned["bundle"]["sha256"] == (
        "4ec1557af6c5442e368b6e8e16a72e4d4f012ad4e70c9b90540a552499e7f403"
    )
    assert pinned["digest"] == (
        "sha256:e59aeb94fb9dce6b406dc574533364a8eab658b4b08f47e8ffddb0edec41dcb8"
    )
    assert b"window.drawChart" in renderer.bundle("charts-r1")


def test_a_bundle_its_manifest_does_not_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    read = renderer._read

    def tampered(name: str) -> bytes:
        return read(name) + b" " if name.endswith(".html") else read(name)

    monkeypatch.setattr(renderer, "_read", tampered)
    with pytest.raises(RendererMismatchError, match="its manifest names"):
        renderer.bundle("charts-r1")


@pytest.mark.parametrize(
    ("chart", "chosen"),
    [
        (CHART, "charts-r1"),
        ({**CHART, "spec": {**CHART["spec"], "version": 9}}, None),  # type: ignore[dict-item]
    ],
    ids=["a version it draws", "a version nothing draws"],
)
def test_the_renderer_is_the_newest_that_draws_every_version(
    chart: dict[str, Any], chosen: str | None
) -> None:
    if chosen is None:
        with pytest.raises(ValueError, match="No renderer"):
            choose_renderer(chart)
    else:
        assert choose_renderer(chart) == chosen


def test_the_manifest_line_names_what_a_differing_image_would_differ_by() -> None:
    line = describe("charts-r1")
    assert "sha256:e59aeb94fb9dce6b406dc574533364a8eab658b4b08f47e8ffddb0edec41dcb8" in line
    assert "r1243" in line
    assert "Playwright 1.63.0" in line
    assert "visual parity" in line


class _Route:
    def __init__(self, url: str) -> None:
        self.request = type("Request", (), {"url": url})()
        self.answer: tuple[str, Any] | None = None

    def fulfill(self, **kwargs: Any) -> None:
        self.answer = ("fulfill", kwargs)

    def abort(self, reason: str) -> None:
        self.answer = ("abort", reason)


class _Socket:
    closed: dict[str, Any] | None = None

    def close(self, **kwargs: Any) -> None:
        self.closed = kwargs


class _Fake:
    """Playwright's sync API, as far as the drawer reaches into it."""

    def __init__(
        self,
        result: dict[str, Any],
        *,
        launch_error: str | None = None,
        evaluate_error: str | None = None,
    ) -> None:
        self.result = result
        self.evaluate_error = evaluate_error
        self.listeners: dict[str, Any] = {}
        self.launch_options: dict[str, Any] = {}
        self.launch_error = launch_error
        self.routes: dict[str, Any] = {}
        self.sockets: dict[str, Any] = {}
        self.context_options: dict[str, Any] = {}
        self.evaluated: Any = None
        self.visited: str | None = None
        self.closed = False
        self.chromium = self

    def __call__(self) -> "_Fake":
        return self

    def __enter__(self) -> "_Fake":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def launch(self, **options: Any) -> "_Fake":
        self.launch_options = options
        if self.launch_error:
            raise RuntimeError(self.launch_error)
        return self

    def new_context(self, **options: Any) -> "_Fake":
        self.context_options = options
        return self

    def route(self, pattern: str, handler: Any) -> None:
        self.routes[pattern] = handler

    def route_web_socket(self, pattern: str, handler: Any) -> None:
        self.sockets[pattern] = handler

    def new_page(self) -> "_Fake":
        return self

    def goto(self, url: str, **_: Any) -> None:
        self.visited = url

    def evaluate(self, script: str, payload: Any) -> dict[str, Any]:
        self.evaluated = (script, payload)
        if self.evaluate_error:
            raise RuntimeError(self.evaluate_error)
        return self.result

    def on(self, event: str, handler: Any) -> None:
        self.listeners[event] = handler

    def is_closed(self) -> bool:
        return False

    def locator(self, selector: str) -> "_Fake":
        assert selector == "#chart"
        return self

    def screenshot(self, **_: Any) -> bytes:
        return b"\x89PNG"

    def close(self) -> None:
        self.closed = True


def test_a_draw_loads_only_the_bundle_under_the_pinned_settings() -> None:
    fake = _Fake({"ok": True, "status": "drawn", "renderer": "charts-r1", "errors": []})
    result = draw_png(CHART, [{"year": 2000, "value": 1.0}], renderer="charts-r1", playwright=fake)

    assert result.png == b"\x89PNG"
    assert fake.visited == "https://renderer.invalid/charts-r1.html"
    assert fake.context_options == {
        "device_scale_factor": 1,
        "locale": "en-US",
        "timezone_id": "UTC",
        "color_scheme": "light",
        "reduced_motion": "reduce",
    }
    assert fake.evaluated[1] == {
        "resource": CHART,
        "rows": [{"year": 2000, "value": 1.0}],
        "width": 1200,
        "scale": 1,
    }
    served, elsewhere = _Route(fake.visited), _Route("https://example.com/x.js")
    fake.routes["**/*"](served)
    fake.routes["**/*"](elsewhere)
    assert served.answer is not None and served.answer[0] == "fulfill"
    assert served.answer[1]["body"] == renderer.bundle("charts-r1")
    assert elsewhere.answer == ("abort", "blockedbyclient")
    socket = _Socket()
    fake.sockets["**/*"](socket)
    assert socket.closed is not None and socket.closed["code"] == 1008
    assert fake.closed


def test_a_bundle_that_throws_is_a_failed_draw_naming_the_error() -> None:
    fake = _Fake({}, evaluate_error="TypeError: rows is not iterable")
    result = draw_png(CHART, [], renderer="charts-r1", playwright=fake)
    assert (result.status, result.reason, result.png) == ("failed", "renderer-error", None)
    assert result.errors == ("TypeError: rows is not iterable",)


def test_a_popup_the_page_opens_is_closed_and_the_blocker_stays_on() -> None:
    fake = _Fake({"ok": True, "status": "drawn", "errors": []})
    draw_png(CHART, [], renderer="charts-r1", playwright=fake)
    assert fake.launch_options == {"ignore_default_args": ["--disable-popup-blocking"]}
    popup, own = Mock(), Mock()
    popup.opener.return_value = object()
    own.opener.return_value = None
    fake.listeners["page"](popup)
    fake.listeners["page"](own)
    popup.close.assert_called_once()
    own.close.assert_not_called()


def test_a_chart_the_bundle_cannot_draw_returns_why_and_no_image() -> None:
    fake = _Fake({"ok": False, "status": "failed", "reason": "invalid-rows", "errors": ["no rows"]})
    result = draw_png(CHART, [], renderer="charts-r1", playwright=fake)
    assert (result.png, result.reason, tuple(result.errors)) == (None, "invalid-rows", ("no rows",))


def test_chromium_not_installed_says_how_to_install_it() -> None:
    fake = _Fake({}, launch_error="Executable doesn't exist. Run: playwright install")
    with pytest.raises(ChartsExtraMissingError, match="playwright install chromium") as raised:
        draw_png(CHART, [], renderer="charts-r1", playwright=fake)
    assert str(raised.value) == CHROMIUM_HINT


def test_without_the_extra_a_draw_says_how_to_install_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(ChartsExtraMissingError) as raised:
        draw_png(CHART, [], renderer="charts-r1")
    assert str(raised.value) == INSTALL_HINT
    assert "bookshelf[charts]" in INSTALL_HINT


def test_importing_the_sdk_and_its_cli_loads_no_browser_driver() -> None:
    code = "import sys, bookshelf, bookshelf._cli; assert 'playwright' not in sys.modules, 'loaded'"
    subprocess.run([sys.executable, "-c", code], check=True)


def test_the_bundle_ships_with_the_licences_of_what_it_carries() -> None:
    renderers = files("bookshelf._charts").joinpath("renderers")
    notices = renderers.joinpath("charts-r1.THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
    for carried in ("react 19.3.1", "@tanstack/charts 0.18.0", "@fontsource-variable/geist 5.3.0"):
        assert f"\n{carried}\nLicense: " in notices
    assert (
        renderers.joinpath("LICENSE")
        .read_text(encoding="utf-8")
        .startswith("Copyright 2026 Climate Resource")
    )
