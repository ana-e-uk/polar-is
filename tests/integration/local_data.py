"""Offline fixtures. Only extracted copies enter the ingestion queue."""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path

import numpy as np
import xarray as xr

from polaris.config import get_settings
from storage.grid_topology import add_carra_projection
from storage.hierarchy import default_levels
from storage.ingest_data.ingest_data import ingest_data

CDS = "copernicusclimatedatastore"
ERA = "era5_single_level"
CARRA = "carra_single_level"
CERRA = "cerra_daily"
FILES = {
    ERA: "2m_temperature_2025.nc",
    CARRA: "2m_temperature_carra_2025_east.nc",
    CERRA: "total_precipitation_cerra_2024-2025.nc",
    "sst": "sea_surface_temperature_2020.nc",
}


def source_path(key):
    return Path(os.environ["POLARIS_REAL_DATA"]) / FILES[key]


def store(root):
    """Give each scenario a clean store, including logs, requests and regridding."""
    base = deepcopy(get_settings())
    paths = {k: root / p.relative_to(base.products_dir.parent)
             for k, p in vars(base).items() if isinstance(p, Path) and k != "_initialize"}
    s = replace(base, **paths, _initialize=root / "initialize")
    s.combined_dataset["cache_dir"] = root / "regridding"
    # These are local fixtures, separate from the remote 15/30 m height products.
    for name, cadence, km, alias, field in (
        (CARRA, "3H", 2.5, "t2m", "2m_temperature"),
        (CERRA, "1D", 5.5, "tp", "total_precipitation"),
    ):
        s.name_docs[CDS][name] = dict(
            display_name=name, temporal_sampling=[cadence],
            variables={alias: field, field: field},
            additional_parameters={"region": ["east"]} if name == CARRA else {},
            grid=dict(type="projected", name="lambert-conformal", resolution=[km], units="km"),
        )
    return s


def levels(*pairs):
    return [dict(space="source" if f == 1 else f"coarsen-{f}", time=t) for f, t in pairs]


POLICY = default_levels()


def extract(key, start, end, y=slice(None), x=slice(None)):
    """Load a bounded subset of the original file, preserving provider axis order."""
    with xr.open_dataset(source_path(key)) as src:
        dims = list(src.dims)
        return src.sel(valid_time=slice(start, end)).isel({dims[-2]: y, dims[-1]: x}).load()


def record(path, data, key=ERA, policy=POLICY, *, origin=None):
    """Write an independent compressed input and supply full projected geometry for crops."""
    alias = next(iter(data.data_vars))
    data.drop_encoding().to_netcdf(path, encoding={alias: dict(zlib=True, complevel=2)})
    row = dict(repository=CDS, dataset=ERA if key == "sst" else key, variable=alias,
               additional_parameters={"region": "east"} if key == CARRA else {},
               temporal_resolution={CARRA: "3H", CERRA: "1D"}.get(key, "1H"),
               spatial_resolution={CARRA: 2.5, CERRA: 5.5}.get(key, .25),
               aggregation="accumulated" if key == CERRA else "average",
               levels=policy, file_paths=[str(path)])
    if origin is not None:
        template = path.with_name(key + "-grid.nc")
        if not template.exists():
            with xr.open_dataset(source_path(key)) as source:
                grid = add_carra_projection(source.isel(valid_time=0, drop=True), alias)
                grid.drop_vars(alias).to_netcdf(template)
        row.update(grid_template=str(template), grid_y_start=origin[0], grid_x_start=origin[1])
    return row


def ingest(settings, *records, separate=False):
    """Submit a local manifest with either embedded or independent management policy."""
    folder = settings.products_dir.parent.parent
    manifest = folder / "manifest.jsonl"
    policy = None
    if separate:
        policy = folder / "management.json"
        policy.write_text(json.dumps([{k: v for k, v in r.items() if k != "file_paths"}
                                      for r in records]))
        records = [{k: v for k, v in r.items() if k not in ("levels", "aggregation")}
                   for r in records]
    manifest.write_text("".join(json.dumps(r) + "\n" for r in records))
    return ingest_data(settings=settings, downloaded_manifest=manifest, data_to_manage=policy)


def query(**changes):
    options = dict(repository=CDS, dataset=ERA, variable="2m_temperature",
                   region=dict(west=10, east=11.75, south=52, north=53.75),
                   time_start="2025-01-01", time_end="2025-01-01",
                   time_unit="Day", coarseness_factor=1, aggregation_method="mean",
                   function="get-data")
    return {**options, **changes}


def check(actual, expected):
    np.testing.assert_allclose(actual, expected, rtol=1e-10, atol=1e-10, equal_nan=True)


def reference(data, factor=1):
    """Use the geographic cell areas for latitude bands away from the poles."""
    a = data.t2m.values[:, ::-1].astype(float)
    w = np.broadcast_to(np.cos(np.deg2rad(data.latitude.values[::-1]))[:, None], a.shape)
    shape = (len(a), a.shape[1] // factor, factor, a.shape[2] // factor, factor)
    return np.average(a.reshape(shape), axis=(2, 4), weights=w.reshape(shape))
