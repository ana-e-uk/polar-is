"""CARRA analysis on height levels. Each download covers one complete domain."""


def build_requests(record, variable, dates, settings):
    if record["temporal_resolution"] != "3H" or variable not in ("temperature", "pressure"):
        raise ValueError("CARRA height downloads support 3H temperature or pressure")
    if "coordinates" in record["remote"]:
        raise ValueError("CARRA height requests require a full region, omit coordinates")
    params = record["additional_parameters"]
    yield (
        "reanalysis-carra-height-levels",
        dict(
            dates,
            domain=f"{params['region']}_domain",
            height_level=[params["height"].replace("m", "_m")],
            product_type="analysis",
            variable=[variable],
            data_format="grib",
            time=[f"{h:02d}:00" for h in range(0, 24, 3)],
        ),
    )
