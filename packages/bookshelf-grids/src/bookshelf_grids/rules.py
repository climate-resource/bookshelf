"""The gridded rule: what a dataset needs before it registers as a ``gridded`` resource.

It needs a CF time dimension, a horizontal grid and units on every data variable.
Any grid spacing passes, because nothing reads a grid as regular yet.
"""

from dataclasses import dataclass

import xarray as xr

from bookshelf_grids.axes import detect_axes

TIME_AXIS = "time-axis"
HORIZONTAL_GRID = "horizontal-grid"
DATA_UNITS = "data-units"


@dataclass(frozen=True)
class Violation:
    """One broken rule, named so a caller can tell the rules apart."""

    rule: str
    message: str


def check_gridded(ds: xr.Dataset) -> list[Violation]:
    """Every way *ds* breaks the gridded rule, empty when it passes."""
    axes = detect_axes(ds)
    violations = []
    if axes.time is None:
        violations.append(
            Violation(
                TIME_AXIS,
                "No CF time dimension: give its coordinate axis='T', standard_name='time' "
                "or units such as 'days since 1850-01-01'.",
            )
        )
    if axes.grid is None:
        violations.append(
            Violation(
                HORIZONTAL_GRID,
                "No horizontal grid: give latitude and longitude coordinates a CF standard_name, "
                "units of degrees_north and degrees_east, or axis Y and X, "
                "or give a HEALPix 'cell' dimension healpix_nside and healpix_order attributes.",
            )
        )
    unitless = sorted(name for name, units in axes.units.items() if units is None)
    if unitless:
        names = ", ".join(repr(name) for name in unitless)
        verb = "has" if len(unitless) == 1 else "have"
        violations.append(
            Violation(
                DATA_UNITS, f"Every data variable needs a units attribute. {names} {verb} none."
            )
        )
    return violations
