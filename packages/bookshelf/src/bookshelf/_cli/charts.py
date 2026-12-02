"""``bookshelf charts``: preview and render a chart bundle before it is published.

Both commands read the chart's sources with the caller's own credential and derive the values its publish would write.
``preview`` draws in the user's browser and needs no extra.
``render`` draws a PNG in Chromium, which needs the ``charts`` extra and ``playwright install chromium``.
"""

import contextlib
import webbrowser
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import typer

from bookshelf._charts.bundle import ChartBundleError, load_chart, same_book_resources
from bookshelf._charts.local import LocalSource
from bookshelf._charts.preview import ChartPayload, newest_renderer, serve
from bookshelf._charts.renderer import (
    ChartsExtraMissingError,
    choose_renderer,
    describe,
    draw_png,
    manifest,
    playwright_version,
)
from bookshelf._charts.sources import ChartSources, PinnedReads
from bookshelf._charts.values import ChartValuesError, values_parquet, values_rows
from bookshelf._cli._runtime import (
    EXIT_INVALID_BUNDLE,
    EXIT_USAGE,
    CliError,
    base_url,
    command_errors,
    command_group,
    emit,
    emit_payload,
    note,
)
from bookshelf._facade import Bookshelf
from bookshelf.publisher.bundle import Bundle, InvalidBundleError

charts_app = command_group("Preview and render chart bundles before they are published.")

_DATA_HELP = (
    "A same-Book source's file as NAME=PATH (CSV or parquet), read as a timeseries. Repeatable."
)
_VOLUME_HELP = (
    "The volume same-Book rows name as their source. Defaults to the recorded bundle's, else blank."
)
_BUNDLE_HELP = (
    "A recorded bundle whose entries feed same-Book sources. Defaults to ./bundle when it exists."
)


def _data_files(values: list[str]) -> dict[str, LocalSource]:
    files = {}
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not name or not path:
            raise CliError(f"--data takes NAME=PATH, not {value!r}", exit_code=EXIT_USAGE)
        try:
            files[name] = LocalSource.from_path(Path(path))
        except (OSError, ValueError) as exc:
            raise CliError(f"cannot read --data {value}: {exc}", exit_code=EXIT_USAGE) from exc
    return files


def _recorded(bundle_dir: Path | None, names: set[str]) -> tuple[dict[str, LocalSource], str]:
    """The same-Book sources a recorded bundle holds, and the volume it frames."""
    root = bundle_dir or Path("bundle")
    if bundle_dir is None and not (root / "manifest.lock").exists():
        return {}, ""
    try:
        bundle = Bundle.read(root)
    except (InvalidBundleError, OSError) as exc:
        raise CliError(f"cannot read the bundle at {root}: {exc}", exit_code=EXIT_USAGE) from exc
    siblings = {}
    for record in bundle.manifest.resources:
        if record.name in names and record.kind == "managed":
            path = bundle.resource_path(record)
            # A recorded file is named by its type, so its declared format says how to read it.
            if record.format == "csv.gz":
                siblings[record.name] = LocalSource.from_csv(
                    path, type=record.type, compression="gzip"
                )
            elif record.format == "csv":
                siblings[record.name] = LocalSource.from_csv(path, type=record.type)
            else:
                siblings[record.name] = LocalSource.from_path(path, type=record.type)
    book = bundle.manifest.book
    return siblings, book.volume if book is not None else ""


class _Sources:
    """Builds a chart's sources afresh for each version of the chart, opening the deployment only once."""

    def __init__(self, data: list[str], bundle_dir: Path | None, volume: str | None) -> None:
        self._data = data
        self._bundle_dir = bundle_dir
        self._volume = volume
        self._stack = contextlib.ExitStack()
        self._pinned: PinnedReads | None = None

    def __enter__(self) -> "_Sources":
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    def for_chart(self, master: Mapping[str, Any]) -> ChartSources:
        given = _data_files(self._data)
        # A file given with --data stands in for the recorded one, which is then never read.
        siblings, volume = _recorded(self._bundle_dir, same_book_resources(master) - set(given))
        siblings.update(given)
        if self._pinned is None and any("volume" in source for source in master["sources"]):
            self._pinned = PinnedReads(self._stack.enter_context(Bookshelf(base_url())))
        return ChartSources(siblings, pinned=self._pinned, volume=self._volume or volume)

    def values(self, master: Mapping[str, Any]) -> Any:  # noqa: ANN401
        return self.for_chart(master).values(master)


@contextlib.contextmanager
def _chart_errors() -> Iterator[None]:
    with command_errors():
        try:
            yield
        except (ChartBundleError, ChartValuesError) as exc:
            raise CliError(str(exc), exit_code=EXIT_INVALID_BUNDLE) from exc


def _note_renderer(renderer: str) -> None:
    note(describe(renderer))
    installed = playwright_version()
    pinned = manifest(renderer)["chromium"]["playwright"]
    if installed is not None and installed != pinned:
        note(
            f"Warning: Playwright {installed} is installed, and the renderer was pinned with {pinned}, "
            "so the image may differ from the platform's."
        )


@charts_app.command("preview")
def preview(
    chart: Path = typer.Argument(..., help="The chart bundle JSON file."),
    watch: bool = typer.Option(False, "--watch", help="Redraw whenever the file changes."),
    data: list[str] = typer.Option([], "--data", help=_DATA_HELP),
    bundle_dir: Path | None = typer.Option(None, "--bundle", help=_BUNDLE_HELP),
    volume: str | None = typer.Option(None, "--volume", help=_VOLUME_HELP),
    port: int = typer.Option(0, "--port", help="Port to serve on. 0 picks a free one."),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the page in the default browser."
    ),
) -> None:
    """Serve a local page that draws the chart, opened in your own browser.

    Prints the page's address, and serves it until interrupted.
    Errors in the bundle or its sources show on the page, over the last good drawing.
    """
    with _chart_errors(), _Sources(data, bundle_dir, volume) as sources:
        payload = ChartPayload(chart, sources.values, watch=watch)
        _note_renderer(newest_renderer())
        server = serve(payload, port=port)
        url = server.url
        emit(url)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()


@charts_app.command("render")
def render(
    chart: Path = typer.Argument(..., help="The chart bundle JSON file."),
    out: Path = typer.Option(Path("."), "--out", help="Directory to write into."),
    data: list[str] = typer.Option([], "--data", help=_DATA_HELP),
    bundle_dir: Path | None = typer.Option(None, "--bundle", help=_BUNDLE_HELP),
    volume: str | None = typer.Option(None, "--volume", help=_VOLUME_HELP),
    width: int = typer.Option(
        1200, "--width", min=320, max=4000, help="Image width in CSS pixels."
    ),
    image: bool = typer.Option(
        True, "--image/--no-image", help="Draw the PNG, or write the values only."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit the summary as JSON."),
) -> None:
    """Write the values the chart's publish would write, and draw it as a PNG.

    The values go to CHART.values.csv and CHART.values.parquet, named after the bundle file.
    The PNG goes to CHART.png, and needs the charts extra and Chromium.

    Where the local values can differ from the publish's:

    \b
    - A same-Book source's rows name their Book 'draft', since it has no edition until it is published,
      and their volume is --volume, the recorded bundle's, or blank.
    - A pinned source's topN goes through the platform's long read, which caps it at 100000.
    - A pinned source that lists years in a filter and also sets a year window reads the years
      inside the window, which is the publish's answer for a file with a column per year.
    """
    with _chart_errors(), _Sources(data, bundle_dir, volume) as sources:
        try:
            master = load_chart(chart)
        except OSError as exc:
            raise CliError(f"cannot read {chart}: {exc}", exit_code=EXIT_USAGE) from exc
        try:
            renderer = choose_renderer(master)
        except ValueError as exc:
            raise CliError(str(exc), exit_code=EXIT_INVALID_BUNDLE) from exc
        frame = sources.values(master)
        out.mkdir(parents=True, exist_ok=True)
        written = {
            "values_csv": out / f"{chart.stem}.values.csv",
            "values_parquet": out / f"{chart.stem}.values.parquet",
        }
        frame.to_csv(written["values_csv"], index=False)
        written["values_parquet"].write_bytes(values_parquet(frame))
        summary: dict[str, Any] = {
            "renderer": renderer,
            "rows": len(frame),
            **{key: str(path) for key, path in written.items()},
        }
        if image:
            _note_renderer(renderer)
            try:
                result = draw_png(master, values_rows(frame), renderer=renderer, width=width)
            except ChartsExtraMissingError as exc:
                emit_payload(summary, json_output=json_output)
                raise CliError(str(exc), exit_code=EXIT_USAGE) from exc
            for warning in result.warnings:
                note(f"Warning: {warning}")
            if result.png is None:
                emit_payload(summary, json_output=json_output)
                problems = "; ".join([result.reason or result.status, *result.errors])
                raise CliError(
                    f"the renderer did not draw the chart: {problems}",
                    exit_code=EXIT_INVALID_BUNDLE,
                )
            png = out / f"{chart.stem}.png"
            png.write_bytes(result.png)
            summary["png"] = str(png)
        emit_payload(summary, json_output=json_output)
