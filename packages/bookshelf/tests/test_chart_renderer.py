"""The vendored renderer bundle, which the local preview page loads."""

from importlib.resources import files
from typing import Any

import pytest

from bookshelf._charts import renderer
from bookshelf._charts.renderer import (
    RendererMismatchError,
    choose_renderer,
    describe,
    manifest,
)

CHART = {
    "version": 1,
    "spec": {"version": 2, "x": "year", "y": "value", "series": ["scenario"]},
    "sources": [{"id": "a", "resource": "r"}],
}


def test_the_vendored_bundle_is_the_one_the_platform_pins() -> None:
    pinned = manifest("charts-r2")
    assert pinned["bundle"]["sha256"] == (
        "af9dc0648dc6bc826eb8092300deb2b0631de21bbc33edb172ae36a0a0c99f66"
    )
    assert pinned["digest"] == (
        "sha256:4e46dcb223fbab67ef94a3f6097c5dadf10bd417800ca88d3f1d0ed062391109"
    )
    assert b"window.drawChart" in renderer.bundle("charts-r2")


def test_a_bundle_its_manifest_does_not_name_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    read = renderer._read

    def tampered(name: str) -> bytes:
        return read(name) + b" " if name.endswith(".html") else read(name)

    monkeypatch.setattr(renderer, "_read", tampered)
    with pytest.raises(RendererMismatchError, match="its manifest names"):
        renderer.bundle("charts-r2")


@pytest.mark.parametrize(
    ("chart", "chosen"),
    [
        (CHART, "charts-r2"),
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
    line = describe("charts-r2")
    assert "sha256:4e46dcb223fbab67ef94a3f6097c5dadf10bd417800ca88d3f1d0ed062391109" in line
    assert "visual parity" in line


def test_the_bundle_ships_with_the_licences_of_what_it_carries() -> None:
    renderers = files("bookshelf._charts").joinpath("renderers")
    notices = renderers.joinpath("charts-r2.THIRD_PARTY_NOTICES.txt").read_text(encoding="utf-8")
    for carried in ("react 19.3.1", "@tanstack/charts 0.18.0", "@fontsource-variable/geist 5.3.0"):
        assert f"\n{carried}\nLicense: " in notices
    assert (
        renderers.joinpath("LICENSE")
        .read_text(encoding="utf-8")
        .startswith("Copyright 2026 Climate Resource")
    )


def test_only_the_renderers_this_bookshelf_carries_are_chosen() -> None:
    assert [entry["id"] for entry in renderer.registry()["renderers"]] == ["charts-r2"]
