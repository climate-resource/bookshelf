"""The chart renderer bundle vendored from the charts package, and drawing with it in Chromium.

The bundle is one HTML file whose ``window.drawChart`` draws a chart resource from long rows.
A browser opened by ``bookshelf charts preview`` and Chromium driven by Playwright both load it,
and the page reaches nothing beyond that file.
Playwright is the ``charts`` extra, so a plain install never pulls in a browser.
"""

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from importlib import metadata
from importlib.resources import files
from typing import Any

INSTALL_HINT = (
    "Drawing chart images needs the charts extra and Chromium: "
    'run "pip install \'bookshelf[charts]\'" and then "playwright install chromium".'
)
CHROMIUM_HINT = 'Chromium is not installed for Playwright: run "playwright install chromium".'
# The address the bundle is answered at, which resolves nowhere, so the page reaches no file of the caller's.
BUNDLE_ORIGIN = "https://renderer.invalid"
PAGE_LOAD_TIMEOUT_MS = 15_000
DRAW_TIMEOUT_MS = 60_000


class ChartsExtraMissingError(RuntimeError):
    """Drawing an image needs Playwright and Chromium, which a plain install leaves out."""


class RendererMismatchError(RuntimeError):
    """The vendored bundle is not the one its manifest names."""


@cache
def _read(name: str) -> bytes:
    return files("bookshelf._charts").joinpath("renderers", name).read_bytes()


def registry() -> dict[str, Any]:
    """The renderer registry: which renderer draws each spec version."""
    loaded: dict[str, Any] = json.loads(_read("renderer-registry.json"))
    return loaded


def manifest(renderer: str) -> dict[str, Any]:
    """The manifest of *renderer*, which names its bundle, Chromium, fonts and page settings."""
    loaded: dict[str, Any] = json.loads(_read(f"{renderer}.manifest.json"))
    return loaded


def manifest_digest(document: Mapping[str, Any]) -> str:
    """A manifest's digest: the sha256 of its canonical JSON without the digest itself."""
    body = {key: value for key, value in document.items() if key != "digest"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"


def bundle(renderer: str) -> bytes:
    """The bundle of *renderer*, checked against its manifest before it is served."""
    pinned = manifest(renderer)
    if manifest_digest(pinned) != pinned.get("digest"):
        raise RendererMismatchError(f"The {renderer} manifest does not match its own digest")
    html = _read(str(pinned["bundle"]["file"]))
    digest = hashlib.sha256(html).hexdigest()
    if digest != pinned["bundle"]["sha256"]:
        raise RendererMismatchError(
            f"The {renderer} bundle has sha256 {digest}, but its manifest names {pinned['bundle']['sha256']}"
        )
    return html


def spec_versions(master: Mapping[str, Any]) -> dict[str, list[int]]:
    """The versions of a chart's spec, or of its figure and every panel and inset spec. Absent means 1."""
    chart: set[int] = set()
    figure: set[int] = set()
    if "figure" not in master:
        chart.add(master["spec"].get("version", 1))
    else:
        figure.add(master["figure"].get("version", 1))
        for panel in master["figure"]["panels"]:
            chart.add(panel["spec"].get("version", 1))
            if panel.get("inset"):
                chart.add(panel["inset"]["spec"].get("version", 1))
    return {"chart": sorted(chart), "figure": sorted(figure)}


def choose_renderer(master: Mapping[str, Any]) -> str:
    """The newest vendored renderer that draws every spec version in *master*.

    Raises
    ------
    ValueError
        No vendored renderer draws them all.
    """
    versions = spec_versions(master)
    for entry in reversed(registry()["renderers"]):
        if all(version in entry["draws"][kind] for kind in versions for version in versions[kind]):
            return str(entry["id"])
    raise ValueError(
        f"No renderer this bookshelf carries draws spec versions {versions}. "
        "Upgrade bookshelf, or write the chart at a version it draws."
    )


def describe(renderer: str) -> str:
    """The renderer manifest as one line, so a local image that differs from the platform's shows why."""
    pinned = manifest(renderer)
    chromium = pinned["chromium"]
    return (
        f"Renderer {pinned['renderer']} (manifest {pinned['digest']}): "
        f"bundle {pinned['bundle']['file']} sha256 {pinned['bundle']['sha256']}, "
        f"Chromium {chromium['version']} r{chromium['revision']} via Playwright {chromium['playwright']}. "
        "A local render promises visual parity with the platform's, not byte parity."
    )


@dataclass(frozen=True)
class DrawResult:
    """What the renderer made of one chart."""

    status: str
    renderer: str
    png: bytes | None = None
    reason: str | None = None
    errors: Sequence[str] = ()
    warnings: Sequence[str] = ()


def _sync_playwright() -> Any:  # noqa: ANN401
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ChartsExtraMissingError(INSTALL_HINT) from exc
    return sync_playwright()


def playwright_version() -> str | None:
    """The installed Playwright's version, or None when the charts extra is not installed."""
    try:
        return metadata.version("playwright")
    except metadata.PackageNotFoundError:
        return None


def draw_png(
    master: Mapping[str, Any],
    rows: list[dict[str, Any]],
    *,
    renderer: str,
    width: int = 1200,
    scale: int = 1,
    playwright: Callable[[], Any] | None = None,
) -> DrawResult:
    """Draw *master* from *rows* in Chromium under the renderer's pinned page settings."""
    html = bundle(renderer)
    pinned = manifest(renderer)
    settings = pinned["settings"]
    url = f"{BUNDLE_ORIGIN}/{pinned['bundle']['file']}"

    def only_the_bundle(route: Any) -> None:  # noqa: ANN401
        if route.request.url == url:
            route.fulfill(body=html, content_type="text/html; charset=utf-8")
        else:
            route.abort("blockedbyclient")

    def refuse_web_socket(socket: Any) -> None:  # noqa: ANN401
        socket.close(code=1008, reason="The chart renderer reaches no network")

    with (playwright or _sync_playwright)() as driver:
        try:
            # Playwright turns the popup blocker off, and nothing a chart draws opens a window.
            browser = driver.chromium.launch(ignore_default_args=["--disable-popup-blocking"])
        except Exception as exc:
            if "playwright install" in str(exc):
                raise ChartsExtraMissingError(CHROMIUM_HINT) from exc
            raise
        try:
            context = browser.new_context(
                device_scale_factor=scale,
                locale=settings["locale"],
                timezone_id=settings["timeZone"],
                color_scheme=settings["colorScheme"],
                reduced_motion=settings["reducedMotion"],
            )
            context.route("**/*", only_the_bundle)
            context.route_web_socket("**/*", refuse_web_socket)
            context.on("page", _close_popup)
            page = context.new_page()
            page.goto(url, timeout=PAGE_LOAD_TIMEOUT_MS)
            try:
                result: dict[str, Any] = page.evaluate(
                    "input => window.drawChart(input)",
                    {"resource": master, "rows": rows, "width": width, "scale": scale},
                )
            except Exception as exc:
                if page.is_closed():
                    raise
                # The bundle threw rather than reporting, which drawing the same chart again repeats.
                result = {"status": "failed", "reason": "renderer-error", "errors": [str(exc)]}
            png = None
            if result.get("ok"):
                png = page.locator("#chart").screenshot(
                    type="png", animations="disabled", timeout=DRAW_TIMEOUT_MS
                )
        finally:
            browser.close()
    return DrawResult(
        status=str(result.get("status", "failed")),
        renderer=str(result.get("renderer", renderer)),
        png=png,
        reason=result.get("reason"),
        errors=tuple(result.get("errors", [])),
        warnings=tuple(result.get("warnings", [])),
    )


def _close_popup(page: Any) -> None:  # noqa: ANN401
    if page.opener() is not None:
        page.close()


__all__ = [
    "INSTALL_HINT",
    "ChartsExtraMissingError",
    "DrawResult",
    "RendererMismatchError",
    "bundle",
    "choose_renderer",
    "describe",
    "draw_png",
    "manifest",
    "manifest_digest",
    "playwright_version",
    "registry",
    "spec_versions",
]
