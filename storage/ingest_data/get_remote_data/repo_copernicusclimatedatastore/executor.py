"""Copernicus Climate Data Store adapter. Dependencies are optional for local ingestion."""

import xarray as xr

from .datasets import carra_height, era5_single_level

DATASETS = {"era5_single_level": era5_single_level, "carra_height": carra_height}


def build_requests(record, variable, start, end, settings):
    dataset = record["dataset"]
    if dataset not in DATASETS:
        raise ValueError(f"No Copernicus adapter for {dataset}")
    definition = settings.name_docs[record["repository"]][dataset]
    if record["spatial_resolution"] not in definition["grid"]["resolution"]:
        raise ValueError("Request must specify the native spatial resolution")
    params = record["additional_parameters"]
    allowed = definition["additional_parameters"]
    if set(params) != set(allowed) or any(
        value not in allowed[k] for k, value in params.items()
    ):
        raise ValueError("Specify a valid value for every dataset parameter")
    dates = dict(
        year=[str(start.year)],
        month=[f"{start.month:02d}"],
        day=[f"{d:02d}" for d in range(start.day, end.day + 1)],
    )
    return DATASETS[dataset].build_requests(record, variable, dates, settings)


def run(request, path, settings, *, client=None):
    if client is None:
        try:
            import cdsapi
        except ImportError as exc:
            raise RuntimeError(
                "Install polar-is[remote] and configure CDS credentials"
            ) from exc
        client = cdsapi.Client()
    grib = request.parameters["data_format"] == "grib"
    raw = path.with_suffix(".grib" if grib else ".download")
    client.retrieve(request.collection, request.parameters).download(str(raw))
    options = {}
    if grib:
        options = dict(
            engine="cfgrib",
            backend_kwargs=dict(
                indexpath="",
                read_keys=[
                    "Latin1InDegrees",
                    "Latin2InDegrees",
                    "LoVInDegrees",
                    "LaDInDegrees",
                    "DxInMetres",
                    "DyInMetres",
                    "iScansNegatively",
                    "jScansPositively",
                    "latitudeOfFirstGridPointInDegrees",
                    "longitudeOfFirstGridPointInDegrees",
                ],
            ),
        )
    with xr.open_dataset(raw, **options) as source:
        data = source
        if grib:
            # The analysis valid time equals its reference time.
            data = data.drop_vars(["valid_time", "step"], errors="ignore")
            requested_height = int(request.parameters["height_level"][0].split("_")[0])
            if "heightAboveGround" in data and (
                data.heightAboveGround.size != 1
                or data.heightAboveGround.item() != requested_height
            ):
                raise ValueError("Unexpected CARRA measurement height")
        aliases = settings.name_docs[request.repository][request.dataset]["variables"]
        names = [v for v in data.data_vars if aliases.get(v) == request.variable]
        if len(names) != 1:
            raise ValueError(f"Expected one field for {request.variable}, found {names}")
        name = request.selector["variable"]
        if name != names[0]:
            data = data.rename_vars({names[0]: name})
        data.to_netcdf(path)
    return raw.stat().st_size
