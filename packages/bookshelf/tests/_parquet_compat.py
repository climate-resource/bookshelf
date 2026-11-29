"""A reference frame for parquet compatibility across pyarrow versions.

Each file under ``tests/parquet_compat/`` is this frame,
encoded by the producer serialiser under the pyarrow version its name records.
Run this module to add one for the installed pyarrow::

    python -m tests._parquet_compat [DIRECTORY]
"""

import datetime as dt
import importlib.metadata
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bookshelf._produce.serialise import serialise

COMPAT_DIR = Path(__file__).parent / "parquet_compat"

# The plain Python values a reader must give back, whatever versions wrote and read the file.
EXPECTED: dict[str, list[Any]] = {
    "region": ["NZL", "AUS", None],
    "variable": ["Emissions|CO2", "Emissions|CH4", "Emissions|CO2"],
    "year": [2000, 2001, 2002],
    "value": [1.5, None, -3.25],
    "count": [1, None, 3],
    "flag": [True, False, None],
    "observed": [
        "2000-01-01T00:00:00+00:00",
        "2001-06-30T12:30:00+00:00",
        None,
    ],
    "day": ["2000-01-01", None, "2002-12-31"],
    "tags": [["a", "b"], [], None],
    "extent": [{"lo": 0.5, "hi": 2.0}, None, {"lo": -1.0, "hi": 1.0}],
}


def reference_frame() -> pd.DataFrame:
    """Build the frame behind ``EXPECTED``, covering each type the serialiser canonicalises."""
    return pd.DataFrame(
        {
            "region": pd.Series(EXPECTED["region"], dtype=object),
            "variable": pd.Categorical(EXPECTED["variable"]),
            "year": pd.Series(EXPECTED["year"], dtype="int64"),
            "value": pd.Series(EXPECTED["value"], dtype="float64"),
            "count": pd.Series(EXPECTED["count"], dtype="Int64"),
            "flag": pd.Series(EXPECTED["flag"], dtype="boolean"),
            # pandas 3 parses to microseconds and pandas 2 to nanoseconds, so the unit is stated.
            "observed": pd.to_datetime(EXPECTED["observed"], utc=True).astype(
                "datetime64[ns, UTC]"
            ),
            "day": pd.Series(
                [None if day is None else dt.date.fromisoformat(day) for day in EXPECTED["day"]],
                dtype=object,
            ),
            "tags": pd.Series(EXPECTED["tags"], dtype=object),
            "extent": pd.Series(EXPECTED["extent"], dtype=object),
        }
    )


def plain(frame: pd.DataFrame) -> dict[str, list[Any]]:
    """Return ``frame`` as plain Python values, so readers with different dtypes compare equal."""
    return {str(column): [_plain(value) for value in frame[column]] for column in frame.columns}


def _plain(value: Any) -> Any:
    if isinstance(value, np.ndarray | list | tuple):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if value is None or value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, float) and np.isnan(value):
        return None
    if isinstance(value, pd.Timestamp | dt.datetime | dt.date):
        return value.isoformat()
    if isinstance(value, np.generic):
        return value.item()
    return value


def compat_filename(pyarrow_version: str) -> str:
    """Name the file a pyarrow version writes."""
    return f"pyarrow-{pyarrow_version}.parquet"


def main(argv: list[str]) -> None:
    """Write the reference frame for the installed pyarrow into a directory."""
    directory = Path(argv[0]) if argv else COMPAT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / compat_filename(importlib.metadata.version("pyarrow"))
    path.write_bytes(serialise(reference_frame(), type="tabular").data)
    print(path)


if __name__ == "__main__":
    main(sys.argv[1:])
