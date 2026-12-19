"""ERA5 requests aligned to complete blocks on the canonical 0–360 grid."""

import math


def _areas(bounds, factor):
    if bounds is None:
        yield None
        return
    west, east, south, north = bounds
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("Expected [west, east, south, north] in degrees")

    def align(low, high, size):
        start = math.floor(low * 4 / factor) * factor
        stop = min(size, (math.floor(high * 4 / factor) + 1) * factor)
        return start / 4, (stop - 1) / 4

    low, high = align(south + 90, north + 90, 721)
    intervals = [(west % 360, east % 360)]
    if west < 0 <= east:
        intervals = [(west % 360, 359.75), (0, east)]
    spans = sorted(align(a, b, 1440) for a, b in intervals)
    if len(spans) == 2 and spans[0][1] + 0.25 >= spans[1][0]:
        spans = [(0, 359.75)]
    for left, right in spans:
        yield [high - 90, left, low - 90, right]


def build_requests(record, variable, dates, settings):
    if record["temporal_resolution"] != "1H":
        raise ValueError("ERA5 downloads require native 1H cadence")
    factor = math.lcm(*settings.supported_coarseness_factors)
    for area in _areas(record["remote"].get("coordinates"), factor):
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
