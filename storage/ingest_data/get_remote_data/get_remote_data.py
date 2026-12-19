"""Plan explicit provider requests and enqueue confirmed local downloads."""

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np
import pandas as pd
import xarray as xr

from storage.catalog import stable_128_bit_id
from storage.ingest_data.downloaded_manifest import append_downloaded_record
from storage.ingest_data.get_remote_data.repo_copernicusclimatedatastore import (
    executor as cds,
)
from storage.ingest_data.product_partitions import _read_jsonl

EXECUTORS = {"copernicusclimatedatastore": cds}


@dataclass(frozen=True)
class DownloadRequest:
    request_id: str
    repository: str
    dataset: str
    collection: str
    parameters: dict
    start: date
    end: date
    variable: str
    selector: dict


def plan_requests(record, settings):
    """Return provider-sized requests without downloading. Dates are inclusive."""
    repository, dataset = record["repository"], record["dataset"]
    if repository not in EXECUTORS:
        raise ValueError(f"No remote adapter for {repository}/{dataset}")
    executor = EXECUTORS[repository]
    definition = settings.name_docs[repository].get(dataset)
    if not definition:
        raise ValueError(f"No remote adapter for {repository}/{dataset}")
    variable = definition["variables"].get(record["variable"])
    if variable is None:
        raise ValueError(f"Unknown provider variable {record['variable']}")
    remote = record["remote"]
    if (
        not isinstance(remote, dict)
        or not {"start", "end"} <= remote.keys()
        or set(remote) - {"start", "end", "coordinates"}
    ):
        raise ValueError("remote requires start, end and optional coordinates")
    start, end = date.fromisoformat(remote["start"]), date.fromisoformat(remote["end"])
    if end < start:
        raise ValueError("Remote end precedes start")
    selector = {k: v for k, v in record.items() if k not in ("aggregation", "levels", "remote")}
    requests = []
    while start <= end:
        next_month = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        last = min(end, next_month - timedelta(days=1))
        for collection, parameters in executor.build_requests(
            record, variable, start, last, settings
        ):
            key = stable_128_bit_id(dict(collection=collection, parameters=parameters))
            requests.append(
                DownloadRequest(
                    key,
                    repository,
                    dataset,
                    collection,
                    parameters,
                    start,
                    last,
                    variable,
                    selector,
                )
            )
        start = next_month
    return requests


def _verify(path, request, settings):
    from storage.ingest_data.standardize import inspect_grid

    definition = settings.name_docs[request.repository][request.dataset]
    with xr.open_dataset(path) as source:
        data, _ = inspect_grid(source)
        if request.selector["variable"] not in data.data_vars:
            raise ValueError("Missing requested variable in download")
        index = pd.DatetimeIndex(data.timestamp.values)
        freq = "1h" if request.dataset == "era5_single_level" else "3h"
        expected = pd.date_range(
            request.start, request.end + timedelta(days=1), freq=freq, inclusive="left"
        )
        if not np.array_equal(index.values, expected.values):
            raise ValueError(f"Incomplete time coverage in {request.collection}")
        if request.dataset == "era5_single_level":
            north, west, south, east = request.parameters.get("area", (90, 0, -90, 359.75))
            step = definition["grid"]["resolution"][0]
            for axis, lo, hi in (("latitude", south, north), ("longitude", west, east)):
                values = data[axis].values
                if axis == "longitude":
                    values = values % 360
                expected_axis = np.arange(lo, hi + step / 2, step)
                if values.ndim != 1 or not np.array_equal(np.sort(values), expected_axis):
                    raise ValueError(f"Incomplete {axis} coverage in download")


def retrieve_requests(records, settings, *, client=None):
    """Runs under the ingestion lock. An interrupted batch reuses confirmed shards."""
    planned = {}
    for record in records:
        for request in plan_requests(record, settings):
            planned.setdefault(request.request_id, request)
    queued = {row.get("request_id"): row for row in _read_jsonl(settings.downloaded_data_)}
    for key, request in planned.items():
        if key in queued:
            continue
        with TemporaryDirectory(dir=settings._downloaded) as directory:
            path = Path(directory) / "verified.nc"
            EXECUTORS[request.repository].run(request, path, settings, client=client)
            _verify(path, request, settings)
            final = settings._downloaded / f"{uuid4().hex}.nc"
            path.replace(final)
            row = dict(
                request.selector,
                request_id=key,
                file_paths=[str(final.resolve())],
                global_era5=request.dataset == "era5_single_level",
            )
            append_downloaded_record(settings.downloaded_data_, row)
    return tuple(planned)
