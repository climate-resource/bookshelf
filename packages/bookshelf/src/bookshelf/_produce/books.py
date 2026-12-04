"""Mutable draft-book handles for producer workflows."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Self
from uuid import UUID

from bookshelf._charts.bundle import chart_bytes, parse_chart, same_book_resources
from bookshelf._consume.presentation import Describable, Sections
from bookshelf._core.client import BookshelfClient
from bookshelf._core.names import book_coordinate
from bookshelf._generated import models
from bookshelf._produce import helpers
from bookshelf._produce.types import AuthorInput, HasTrackingId, UsedInput
from bookshelf._produce.visibility import INHERIT, VisibilityInput

if TYPE_CHECKING:
    from bookshelf._produce.activities import Activity


DEFAULT_WRITE_TYPE = "tabular"
"""The resource type :meth:`DraftBook.write` records when the caller states none.

``tabular`` is the generic table, so a frame is never catalogued as something it might not be.
A producer that wants the platform's timeseries treatment states ``type="timeseries"``.
"""


def _written_name(resource: object) -> str:
    """Return the name a handle was registered under, refusing one that never took a name."""
    name: object = getattr(resource, "name", None)
    if not isinstance(name, str) or not name:
        raise ValueError(
            "book.add needs a resource registered under a name, and this handle has none. "
            "Register it with name= or attach it with book.attach(resource, name_in_book=...)."
        )
    return name


def _attach_request(
    resource: HasTrackingId | str | UUID,
    *,
    name_in_book: str,
    data_dictionary: Sequence[models.DataDictionaryEntry] | None,
) -> models.BookEntryAttach:
    """Build an attachment while preserving an omitted dictionary field."""
    tracking_id = (
        UUID(str(resource)) if isinstance(resource, str | UUID) else UUID(str(resource.tracking_id))
    )
    if data_dictionary is None:
        return models.BookEntryAttach(tracking_id=tracking_id, name_in_book=name_in_book)
    return models.BookEntryAttach(
        tracking_id=tracking_id,
        name_in_book=name_in_book,
        data_dictionary=list(data_dictionary),
    )


def _sidecar_name(name: str) -> str:
    """Return the entry name the plotted values of figure or chart ``name`` are written under."""
    return f"{name}-data"


# The type each kind of plot writes its ``data=`` as: a chart reads a timeseries' year axis.
_SIDECAR_TYPES = {models.ResourceType.figure: "tabular", models.ResourceType.chart: "timeseries"}


def _check_plot_data(
    type: str | models.ResourceType, name: str, obj: object, data: object | None
) -> None:
    """Refuse plotted values for anything but a figure or a chart, before anything is registered.

    A chart reads its values through a source, so it must name the entry they are written under.
    """
    if data is None:
        return
    if type not in _SIDECAR_TYPES:
        raise ValueError(
            f"data= records the values a figure or chart plots, and this write is type {str(type)!r}. "
            'Pass type="figure" or type="chart", or write the values as their own entry.'
        )
    if type == models.ResourceType.chart:
        sidecar = _sidecar_name(name)
        if sidecar not in same_book_resources(parse_chart(chart_bytes(obj))):
            raise ValueError(
                f"data= is written as {sidecar!r}, and chart {name!r} names no source {sidecar!r}. "
                f'Add a source {{"id": ..., "resource": "{sidecar}"}} to the chart.'
            )


class DraftBook(Describable):
    """Mutable draft-book handle."""

    _title = "Bookshelf Draft Book"
    metadata: models.BookDetail
    _attached: list[str]

    def _record_attached(self, name_in_book: str) -> None:
        """Note a name this handle has attached, so a printed draft says what is on it."""
        if name_in_book not in self._attached:
            self._attached.append(name_in_book)

    def _summary(self) -> tuple[str, Sections]:
        metadata = self.metadata
        coordinate = book_coordinate(metadata.version, metadata.edition)
        return (
            f"{self._title} {metadata.series_name!r} {coordinate} "
            f"(attached: {len(self._attached)})",
            {
                "Book": {
                    "status": metadata.status,
                    "visibility": metadata.visibility.value,
                    "book_id": metadata.book_id,
                },
                "Attached": self._attached,
            },
        )

    def __init__(
        self,
        client: BookshelfClient,
        detail: models.BookDetail,
        *,
        activity: Callable[[], Activity] | None = None,
    ) -> None:
        self._client = client
        self.metadata = detail
        # The activity book.write registers through.
        # A book drafted without one can still attach resources the caller registered itself, so this stays optional.
        self._activity = activity
        self._attached: list[str] = []

    def _writing_activity(self) -> Activity:
        if self._activity is None:
            raise RuntimeError(
                "book.write needs the activity its sink opens, and this book was drafted without one. "
                "Register through bs.activity(...) and attach with book.add."
            )
        return self._activity()

    def write(
        self,
        name: str,
        obj: object,
        *,
        type: str | models.ResourceType = DEFAULT_WRITE_TYPE,
        used: Sequence[UsedInput] = (),
        data: object | None = None,
        data_dictionary: Sequence[models.DataDictionaryEntry] | None = None,
        visibility: VisibilityInput = INHERIT,
        tags: Sequence[str] = (),
        description: str | None = None,
        authors: Sequence[AuthorInput] | None = None,
        doi: str | None = None,
        citation: str | None = None,
        license: str | None = None,
        license_url: str | None = None,
        caption: str | None = None,
        alt_text: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        format: str | None = None,
    ) -> Any:  # noqa: ANN401
        """Register one output and attach it under ``name`` in a single call.

        This is sugar over the layered form,
        and it produces the same bundle as registering inside ``bs.activity(...)``
        and then calling :meth:`add`.
        The resource name and the book entry name are one name,
        because that is what replay addresses the resource by.

        The catalogue fields describe this resource rather than the book holding it,
        so a derived output credits whoever produced it and nothing is inherited.

        ``caption`` and ``alt_text`` are the words a ``type="figure"`` carries on the website,
        and a public figure is refused here unless it has an ``alt_text``.
        ``data`` records the values a ``type="figure"`` plots beside it,
        as a ``tabular`` entry named ``{name}-data`` that the figure was drawn from.
        For a ``type="chart"`` it is a ``timeseries`` entry, which the chart names as a source.
        The values carry the figure's or chart's ``used`` inputs and ``visibility``.
        """
        _check_plot_data(type, name, obj, data)
        activity = self._writing_activity()
        helpers.check_figure_facts(
            type,
            helpers.visibility(visibility, activity.default_visibility),
            name=name,
            caption=caption,
            alt_text=alt_text,
        )
        sidecar = None
        if data is not None:
            sidecar = self.write(
                _sidecar_name(name),
                data,
                type=_SIDECAR_TYPES[models.ResourceType(type)],
                used=used,
                visibility=visibility,
            )
            used = self._figure_used(used, sidecar)
        resource = activity.register(
            obj,
            type=type,
            name=name,
            used=used,
            visibility=visibility,
            tags=tags,
            description=description,
            authors=authors,
            doi=doi,
            citation=citation,
            license=license,
            license_url=license_url,
            caption=caption,
            alt_text=alt_text,
            metadata=metadata,
            format=format,
        )
        self.attach(resource, name_in_book=name, data_dictionary=data_dictionary)
        if sidecar is not None:
            self._cite_sidecar(resource, sidecar)
        return resource

    def write_chart(
        self,
        name: str,
        bundle: object,
        *,
        data: object | None = None,
        used: Sequence[UsedInput] = (),
        visibility: VisibilityInput = INHERIT,
        tags: Sequence[str] = (),
        description: str | None = None,
        authors: Sequence[AuthorInput] | None = None,
        license: str | None = None,
        license_url: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> Any:  # noqa: ANN401
        """Register a chart resource under ``name``, from a chart bundle in either wrapper shape.

        ``bundle`` is the bundle as a dict, which is written as canonical JSON,
        or as JSON bytes or a ``Path``, which are written as given.
        A single chart is ``{version, spec, transforms, sources}``,
        and a multi-panel chart is ``{version, figure, transforms, sources}``.
        A source either names an entry of this Book, ``{"id", "resource"}``,
        or is pinned to a published edition, ``{"id", "volume", "version", "edition", "resource"}``.

        ``data`` records a timeseries beside the chart as ``{name}-data``,
        and the chart must name it as a source.
        When the Book is published, the platform writes the rows the chart draws as ``{name}.values``.
        Run ``bookshelf charts preview`` to see it first, or ``bookshelf charts values`` for its values.
        """
        return self.write(
            name,
            bundle,
            type=models.ResourceType.chart,
            used=used,
            data=data,
            visibility=visibility,
            tags=tags,
            description=description,
            authors=authors,
            license=license,
            license_url=license_url,
            metadata=metadata,
        )

    def _figure_used(self, used: Sequence[UsedInput], sidecar: UsedInput) -> Sequence[UsedInput]:
        """The inputs a figure registers with, given the plotted values written beside it."""
        return [*used, sidecar]

    def _cite_sidecar(self, figure: HasTrackingId, sidecar: HasTrackingId) -> None:
        """Record that ``figure`` was drawn from ``sidecar``, when registering it did not."""

    def add(self, *resources: HasTrackingId) -> Self:
        """Attach already registered resources, each under the name it registered as."""
        for resource in resources:
            self.attach(resource, name_in_book=_written_name(resource))
        return self

    @property
    def book_id(self) -> UUID:
        return self.metadata.book_id

    @property
    def status(self) -> str:
        return self.metadata.status

    def attach(
        self,
        resource: HasTrackingId | str | UUID,
        *,
        name_in_book: str,
        data_dictionary: Sequence[models.DataDictionaryEntry] | None = None,
    ) -> models.BookEntryAttachResponse:
        """Attach a resource under a book-local name and optional entry dictionary.

        Omitting ``data_dictionary`` preserves the dictionary on an existing entry.
        Pass an empty sequence to clear it.
        """
        request = _attach_request(
            resource,
            name_in_book=name_in_book,
            data_dictionary=data_dictionary,
        )
        response = self._client.attach_entry(str(self.book_id), request)
        self._record_attached(name_in_book)
        return response

    def publish(self) -> Self:
        """Publish the assembled draft and update this handle in place."""
        self.metadata = self._client.publish_book(str(self.book_id))
        return self


__all__ = ["DEFAULT_WRITE_TYPE", "DraftBook"]
