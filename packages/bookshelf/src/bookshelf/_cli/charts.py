"""``bookshelf charts``: preview a chart bundle and write its values before it is published.

Both commands read the chart's sources with the caller's own credential and derive the rows its publish would.
``preview`` posts the chart with its rows to Bookshelf, whose page draws it in the user's own browser.
"""

import contextlib
import webbrowser
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import typer

from bookshelf._charts.bundle import ChartBundleError, load_chart, same_book_resources
from bookshelf._charts.draft import ChartDraft, changes, draft_body, page_url
from bookshelf._charts.local import LocalSource
from bookshelf._charts.preview import ChartPayload, newest_renderer, serve
from bookshelf._charts.renderer import describe
from bookshelf._charts.sources import ChartSources, PinnedReads
from bookshelf._charts.values import ChartValuesError, values_parquet
from bookshelf._cli._runtime import (
    EXIT_INVALID_BUNDLE,
    EXIT_USAGE,
    CliError,
    base_url,
    command_errors,
    command_group,
    emit,
    emit_json,
    emit_payload,
    note,
)
from bookshelf._facade import Bookshelf
from bookshelf.publisher.bundle import Bundle, InvalidBundleError

charts_app = command_group(
    "Preview chart bundles and write their values before they are published."
)

_DATA_HELP = (
    "A same-Book source's file as NAME=PATH (CSV or parquet), read as a timeseries. Repeatable."
)
_VOLUME_HELP = (
    "The volume same-Book rows name as their source. Defaults to the recorded bundle's, else blank. "
    "Only values and --local use it: a draft posted to Bookshelf names same-Book rows' Book 'draft' "
    "and leaves their volume blank."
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
        self._shelf: Bookshelf | None = None
        self._pinned: PinnedReads | None = None

    @property
    def shelf(self) -> Bookshelf:
        """The deployment, opened on first use."""
        if self._shelf is None:
            self._shelf = self._stack.enter_context(Bookshelf(base_url()))
        return self._shelf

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
            self._pinned = PinnedReads(self.shelf)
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


_SIGN_IN = (
    "The draft holds the chart's rows, so only members of your organisation can open it. "
    "Sign in to Bookshelf in the browser to see it. It expires on {expires}."
)


def _load(chart: Path) -> dict[str, Any]:
    try:
        return load_chart(chart)
    except OSError as exc:
        raise CliError(f"cannot read {chart}: {exc}", exit_code=EXIT_USAGE) from exc


def _draft_body(chart: Path, sources: _Sources) -> dict[str, Any]:
    master = _load(chart)
    return draft_body(master, sources.for_chart(master).drawn(master))


def _preview_on_bookshelf(
    chart: Path, sources: _Sources, *, watch: bool, open_browser: bool, json_output: bool
) -> None:
    draft = ChartDraft(sources.shelf._client)
    for _ in changes(chart) if watch else [None]:
        try:
            created, new = draft.send(_draft_body(chart, sources))
        except Exception as exc:
            # A half-written save can break the bundle in any way, so watching outlives it.
            if not watch:
                raise
            note(f"Error: {exc}")
            note("Waiting for the next change.")
            continue
        url = page_url(base_url(), created)
        for problem in created.problems or []:
            note(f"Warning: the spec breaks its schema at {problem}")
        if json_output:
            emit_json({**created.model_dump(mode="json"), "page": url})
        elif new:
            emit(url)
        if new:
            note(_SIGN_IN.format(expires=created.expires_at))
            if open_browser:
                webbrowser.open(url)
        else:
            note(f"Posted revision {created.revision}.")


def _preview_locally(
    chart: Path, sources: _Sources, *, watch: bool, port: int, open_browser: bool
) -> None:
    payload = ChartPayload(chart, sources.values, watch=watch)
    note(describe(newest_renderer()))
    server = serve(payload, port=port)
    url = server.url
    emit(url)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    finally:
        server.server_close()


@charts_app.command("preview")
def preview(
    chart: Path = typer.Argument(..., help="The chart bundle JSON file."),
    watch: bool = typer.Option(False, "--watch", help="Post again whenever the file changes."),
    data: list[str] = typer.Option([], "--data", help=_DATA_HELP),
    bundle_dir: Path | None = typer.Option(None, "--bundle", help=_BUNDLE_HELP),
    volume: str | None = typer.Option(None, "--volume", help=_VOLUME_HELP),
    local: bool = typer.Option(
        False, "--local", help="Serve the page from this machine, without Bookshelf or a login."
    ),
    port: int = typer.Option(0, "--port", help="Port --local serves on. 0 picks a free one."),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the page in the default browser."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit each posted draft as a JSON line. Not with --local."
    ),
) -> None:
    """Post the chart and its rows to Bookshelf as a preview draft, and open its page in your browser.

    The page draws every image the publish would make, with the renderer the platform would use,
    and lists the schema problems and the plotted values.
    Prints the page's address.
    The draft holds the chart's rows, so only members of your organisation can open it,
    signed in to Bookshelf in the browser.
    It expires after 7 days.

    --watch posts again whenever the file changes, under the same address, and the open page follows.
    An error in the bundle or its sources is printed, and the next change is posted.

    --local instead serves a page from this machine until interrupted, for work without a network or a login.
    It draws one image at the window's width, with the renderer this bookshelf carries.
    """
    with _chart_errors(), _Sources(data, bundle_dir, volume) as sources:
        if local and json_output:
            raise CliError("--json does not apply with --local", exit_code=EXIT_USAGE)
        try:
            if local:
                _preview_locally(chart, sources, watch=watch, port=port, open_browser=open_browser)
            else:
                _preview_on_bookshelf(
                    chart, sources, watch=watch, open_browser=open_browser, json_output=json_output
                )
        except KeyboardInterrupt:
            pass


@charts_app.command("values")
def values(
    chart: Path = typer.Argument(..., help="The chart bundle JSON file."),
    out: Path = typer.Option(Path("."), "--out", help="Directory to write into."),
    data: list[str] = typer.Option([], "--data", help=_DATA_HELP),
    bundle_dir: Path | None = typer.Option(None, "--bundle", help=_BUNDLE_HELP),
    volume: str | None = typer.Option(None, "--volume", help=_VOLUME_HELP),
    json_output: bool = typer.Option(False, "--json", help="Emit the summary as JSON."),
) -> None:
    """Write the values the chart's publish would write.

    The values go to CHART.values.csv and CHART.values.parquet, named after the bundle file.

    Where the local values can differ from the publish's:

    \b
    - A same-Book source's rows name their Book 'draft', since it has no edition until it is published,
      and their volume is --volume, the recorded bundle's, or blank.
    - A pinned source's topN goes through the platform's long read, which caps it at 100000.
    - A pinned source that lists years in a filter and also sets a year window reads the years
      inside the window, which is the publish's answer for a file with a column per year.
    """
    with _chart_errors(), _Sources(data, bundle_dir, volume) as sources:
        master = _load(chart)
        frame = sources.values(master)
        out.mkdir(parents=True, exist_ok=True)
        written = {
            "values_csv": out / f"{chart.stem}.values.csv",
            "values_parquet": out / f"{chart.stem}.values.parquet",
        }
        frame.to_csv(written["values_csv"], index=False)
        written["values_parquet"].write_bytes(values_parquet(frame))
        summary = {"rows": len(frame), **{key: str(path) for key, path in written.items()}}
        emit_payload(summary, json_output=json_output)
