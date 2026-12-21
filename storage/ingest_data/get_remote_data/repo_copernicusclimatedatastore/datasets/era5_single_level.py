"""ERA5 requests on native quarter-degree coordinates, split at the 0° seam."""

import math


def _areas(bounds):
    if bounds is None:
        yield None
        return
    west, east, south, north = bounds
    # A single native row or column has equal inclusive endpoints.
    if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
        raise ValueError("Expected [west, east, south, north] in degrees")

    def align(low, high):
        return math.floor(low * 4) / 4, math.floor(high * 4) / 4

    low, high = align(south, north)
    intervals = [(west % 360, east % 360)]
    if west < 0 <= east:
        intervals = [(west % 360, 359.75), (0, east)]
    spans = sorted(align(a, b) for a, b in intervals)
    if len(spans) == 2 and spans[0][1] + 0.25 >= spans[1][0]:
        spans = [(0, 359.75)]
    for left, right in spans:
        yield [high, left, low, right]


def build_requests(record, variable, dates, settings):
    if record["temporal_resolution"] != "1H":
        raise ValueError("ERA5 downloads require native 1H cadence")
    for area in _areas(record["remote"].get("coordinates")):
        params = dict(
            dates,
            variable=[variable],
            product_type=["reanalysis"],
            time=[f"{h:02d}:00" for h in range(24)],
            data_format="netcdf",
            download_format="unarchived",
        )
        if area is not None:
            params["area"] = area
        yield "reanalysis-era5-single-levels", params
