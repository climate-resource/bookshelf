"""The chart renderer bundle vendored from the charts package, which the local preview page loads.

The bundle is one HTML file whose ``window.drawChart`` draws a chart resource from long rows,
and the page reaches nothing beyond that file.
"""

import hashlib
import json
from collections.abc import Mapping
from functools import cache
from importlib.resources import files
from typing import Any


class RendererMismatchError(RuntimeError):
    """The vendored bundle is not the one its manifest names."""


@cache
def _read(name: str) -> bytes:
    return files("bookshelf._charts").joinpath("renderers", name).read_bytes()


def registry() -> dict[str, Any]:
    """The renderer registry, less the renderers whose bundles this bookshelf does not carry."""
    loaded: dict[str, Any] = json.loads(_read("renderer-registry.json"))
    carried = files("bookshelf._charts").joinpath("renderers")
    loaded["renderers"] = [
        entry
        for entry in loaded["renderers"]
        if carried.joinpath(f"{entry['id']}.manifest.json").is_file()
    ]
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
    """The renderer manifest as one line, so a drawing that differs from the platform's shows why."""
    pinned = manifest(renderer)
    return (
        f"Renderer {pinned['renderer']} (manifest {pinned['digest']}): "
        f"bundle {pinned['bundle']['file']} sha256 {pinned['bundle']['sha256']}. "
        "Your browser promises visual parity with the platform's images, not byte parity."
    )


__all__ = [
    "RendererMismatchError",
    "bundle",
    "choose_renderer",
    "describe",
    "manifest",
    "manifest_digest",
    "registry",
    "spec_versions",
]
