"""A chart posted to Bookshelf as a preview draft, carrying the rows its sources resolved to.

The draft's page on Bookshelf draws the chart in the reader's own browser with the renderer the platform would use.
A draft with rows is readable only by members of the poster's organisation, and expires after 7 days.
"""

import datetime as dt
import json
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from bookshelf._charts.values import ChartValuesError, values_rows
from bookshelf._core import errors
from bookshelf._core.client import BookshelfClient
from bookshelf._generated import models

# The platform's draw cap, which a draft's rows may not exceed in all.
MAX_DRAFT_ROWS = 60_000
# The most a draft's JSON may weigh, rows included.
MAX_DRAFT_BYTES = 16 * 1024 * 1024
POLL_SECONDS = 0.5


def _json_cell(value: object) -> object:
    """A cell JSON can carry: a temporal value as ISO text and a decimal as a float."""
    if isinstance(value, dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def draft_body(master: Mapping[str, Any], frames: Mapping[str, pd.DataFrame]) -> dict[str, Any]:
    """The chart bundle with each source's drawn rows under ``rows``, keyed by source id.

    Raises
    ------
    ChartValuesError
        The rows are more than a draft holds.
    """
    rows = {
        source_id: [
            {key: _json_cell(value) for key, value in row.items()} for row in values_rows(frame)
        ]
        for source_id, frame in frames.items()
    }
    count = sum(len(source_rows) for source_rows in rows.values())
    if count > MAX_DRAFT_ROWS:
        raise ChartValuesError(
            f"The chart draws {count} rows, and a preview holds at most {MAX_DRAFT_ROWS}. "
            "Narrow its sources' filters, years or topN."
        )
    body = {**master, "rows": rows}
    size = len(
        json.dumps(body, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
    )
    if size > MAX_DRAFT_BYTES:
        raise ChartValuesError(
            f"The chart and its rows take {size} bytes, and a preview holds at most {MAX_DRAFT_BYTES}"
        )
    return body


@dataclass
class ChartDraft:
    """One preview draft, posted on the first send and replaced under the same id after that."""

    client: BookshelfClient
    draft_id: str | None = None

    def send(self, body: Mapping[str, Any]) -> tuple[models.ChartDraftCreated, bool]:
        """Post or replace the draft, returning the platform's answer and whether the id is new.

        A draft that has expired, or that another sign-in posted, is posted afresh under a new id.
        """
        if self.draft_id is not None:
            try:
                return self.client.replace_chart_draft(self.draft_id, body), False
            except (errors.NotFoundError, errors.ForbiddenError):
                self.draft_id = None
        created = self.client.create_chart_draft(body)
        self.draft_id = created.id
        return created, True


def page_url(base_url: str, draft: models.ChartDraftCreated) -> str:
    """The address of the draft's page on Bookshelf."""
    return f"{base_url.rstrip('/')}{draft.url}"


def _stamp(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
    except OSError:
        return (0, 0)
    return (stat.st_mtime_ns, stat.st_size)


def changes(path: Path, *, interval: float = POLL_SECONDS) -> Iterator[None]:
    """Yield once at once, and again each time the file at *path* changes. Never ends."""
    last = None
    while True:
        stamp = _stamp(path)
        if stamp != last:
            last = stamp
            yield
        time.sleep(interval)


__all__ = ["MAX_DRAFT_BYTES", "MAX_DRAFT_ROWS", "ChartDraft", "changes", "draft_body", "page_url"]
