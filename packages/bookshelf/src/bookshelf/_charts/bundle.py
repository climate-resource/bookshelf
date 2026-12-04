"""A chart bundle: the chart resource's master, in either saved-chart wrapper shape.

The platform validates a bundle against its schema when the chart is registered.
The checks here catch the mistakes that would stop a local render first, and leave the rest to it.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# The most sources a chart may hold across all its panels.
MAX_SOURCES = 20
# A chart bundle is a small JSON document, which the platform parses whole.
MAX_CHART_BYTES = 2 * 1024 * 1024


class ChartBundleError(ValueError):
    """A chart bundle is not one the platform would register."""


def _refuse_constant(name: str) -> None:
    # JavaScript's JSON.parse refuses these, so the charts package could not read the bundle.
    raise ChartBundleError(f"{name} is not JSON")


def _check_size(data: bytes) -> None:
    if len(data) > MAX_CHART_BYTES:
        raise ChartBundleError(f"a chart bundle must be at most {MAX_CHART_BYTES} bytes")


def parse_chart(data: bytes) -> dict[str, Any]:
    """Parse and check a chart bundle's bytes."""
    _check_size(data)
    try:
        master = json.loads(data, parse_constant=_refuse_constant)
    except ValueError as exc:
        raise ChartBundleError(f"a chart bundle must be JSON: {exc}") from exc
    check_chart(master)
    checked: dict[str, Any] = master
    return checked


def load_chart(path: Path) -> dict[str, Any]:
    """Read and check the chart bundle at *path*."""
    return parse_chart(path.read_bytes())


def chart_bytes(obj: object) -> bytes:
    """A chart bundle's master bytes: a file or bytes as given, or a mapping as canonical JSON."""
    if isinstance(obj, Path):
        obj = obj.read_bytes()
    if isinstance(obj, bytes):
        parse_chart(obj)
        return obj
    if isinstance(obj, Mapping):
        check_chart(obj)
        try:
            data = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        except (TypeError, ValueError) as exc:
            raise ChartBundleError(f"a chart bundle must be JSON: {exc}") from exc
        _check_size(data)
        return data
    raise TypeError(
        f"Cannot serialise {obj.__class__.__name__!r} for resource type 'chart', "
        "pass the chart bundle as a dict, or JSON bytes or a Path to a JSON file."
    )


def check_chart(master: object) -> None:
    """Refuse a bundle whose wrapper or sources a local render could not read."""
    if not isinstance(master, Mapping):
        raise ChartBundleError("a chart bundle must be a JSON object")
    if ("spec" in master) == ("figure" in master):
        raise ChartBundleError(
            "a chart bundle holds exactly one of 'spec' (a single chart) or 'figure' (a multi-panel chart)"
        )
    specs = _specs(master)
    sources = master.get("sources")
    if not isinstance(sources, list):
        raise ChartBundleError("a chart bundle must list its 'sources'")
    if len(sources) > MAX_SOURCES:
        raise ChartBundleError(
            f"a chart holds at most {MAX_SOURCES} sources, and this one has {len(sources)}"
        )
    ids = set()
    for source in sources:
        if not isinstance(source, Mapping) or not {"id", "resource"} <= set(source):
            raise ChartBundleError("each chart source needs an 'id' and a 'resource'")
        if not isinstance(source["id"], str) or not isinstance(source["resource"], str):
            raise ChartBundleError("a chart source's 'id' and 'resource' are strings")
        if source["id"] in ids:
            raise ChartBundleError(f"source id '{source['id']}' is repeated")
        ids.add(source["id"])
        if "volume" in source and not isinstance(source.get("edition"), int):
            raise ChartBundleError(
                f"source '{source['id']}' is pinned to another volume, so it names its 'version' "
                "and an integer 'edition'"
            )
        if "figure" in master and source.get("panel") not in specs:
            raise ChartBundleError(
                f"source '{source['id']}' of a multi-panel chart names its 'panel', "
                f"one of {', '.join(sorted(specs))}"
            )


def _specs(master: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The chart's specs by the panel name a source gives, each checked to plot an x and a y."""
    if "spec" in master:
        specs = {"": master["spec"]}
    else:
        figure = master["figure"]
        panels = figure.get("panels") if isinstance(figure, Mapping) else None
        if not isinstance(panels, list) or not all(isinstance(panel, Mapping) for panel in panels):
            raise ChartBundleError("a multi-panel chart's 'figure' lists its 'panels'")
        specs = {}
        for panel in panels:
            specs[str(panel.get("id"))] = panel.get("spec")
            inset = panel.get("inset")
            if inset:
                specs[f"{panel.get('id')}.inset"] = (
                    inset.get("spec") if isinstance(inset, Mapping) else None
                )
    for name, spec in specs.items():
        if not isinstance(spec, Mapping) or "x" not in spec or "y" not in spec:
            where = f"panel '{name}'" if name else "the chart"
            raise ChartBundleError(f"the spec of {where} must name its 'x' and 'y'")
    return specs


def same_book_resources(master: Mapping[str, Any]) -> set[str]:
    """The entries of the chart's own Book that its sources name."""
    return {source["resource"] for source in master["sources"] if "volume" not in source}


__all__ = [
    "ChartBundleError",
    "chart_bytes",
    "check_chart",
    "load_chart",
    "parse_chart",
    "same_book_resources",
]
