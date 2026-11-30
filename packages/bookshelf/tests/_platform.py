"""A mocked platform serving one timeseries book, shared by the read tests."""

import io
import re

import httpx
import pandas as pd

from bookshelf._core.hashing import sha256_hex
from tests import _core_payloads as payloads

BASE_URL = "https://bookshelf.test"
TRACKING_ID = payloads.RESOURCE_READ["tracking_id"]
BOOK_ID = payloads.BOOK_DETAIL["book_id"]

WIDE = pd.DataFrame(
    {
        "model": ["m"] * 3,
        "region": ["NZL", "NZL", "AUS"],
        "scenario": ["s"] * 3,
        "unit": ["Mt CO2/yr", "Mt CH4/yr", "Mt CO2/yr"],
        "variable": ["Emissions|CO2", "Emissions|CH4", "Emissions|CO2"],
        "2000-01-01": [1.0, 2.0, 3.0],
        "2001-01-01 00:00:00": [1.5, 2.5, 3.5],
    }
)


def _parquet(frame: pd.DataFrame) -> bytes:
    buffer = io.BytesIO()
    frame.to_parquet(buffer)
    return buffer.getvalue()


BOOKS = dict(
    payloads.BOOK_LIST,
    items=[
        dict(
            payloads.book_list_item(status="published"),
            id=BOOK_ID,
            volume_name="primap-hist",
            version="v2.6",
            edition=1,
        )
    ],
    total=1,
)
ENTRIES = {
    "items": [
        dict(
            payloads.ENTRY_ATTACHED,
            name_in_book="by_country",
            type="timeseries",
            visibility="public",
        )
    ],
    "next_cursor": None,
}


def _platform(
    *,
    frame: pd.DataFrame = WIDE,
    external: bool = False,
) -> httpx.MockTransport:
    """``primap-hist`` v2.6 e1, holding one timeseries entry.

    An ``external`` entry is a pointer the platform reads in place, so only ``/data`` serves it.
    """
    content = _parquet(frame)
    resource = dict(payloads.RESOURCE_READ, hash=sha256_hex(content))

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "s3.example":
            return httpx.Response(200, content=content)
        if path == "/v1/books":
            return httpx.Response(200, json=BOOKS)
        if re.fullmatch(r"/v1/books/[^/]+/entries", path):
            return httpx.Response(200, json=ENTRIES)
        if path == f"/v1/resources/{TRACKING_ID}/download":
            if external:
                return httpx.Response(
                    200, json={"presigned_url": "s3://elsewhere/by_country", "expires_in": 900}
                )
            return httpx.Response(200, json=payloads.DOWNLOAD)
        if external and path == f"/v1/resources/{TRACKING_ID}/data":
            return httpx.Response(
                200, content=content, headers={"content-type": "application/parquet"}
            )
        if path == f"/v1/resources/{TRACKING_ID}":
            return httpx.Response(200, json=resource)
        return httpx.Response(404, json={"detail": f"unhandled {path}"})

    return httpx.MockTransport(handler)
