"""Plan explicit provider requests and enqueue confirmed local downloads."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np
import pandas as pd
import xarray as xr

from storage.catalog import stable_128_bit_id
from storage.grid_topology import CARRA_DOMAINS, domain_key, era5_axes
from storage.hierarchy import FREQUENCIES, product_policy, union_levels
from storage.ingest_data.estimate import estimate_provider_requests
from storage.limits import storage_budget
from storage.ingest_data.downloaded_manifest import _read_jsonl, append_downloaded_record
from storage.ingest_data.get_remote_data.repo_copernicusclimatedatastore import (
    executor as cds,
)
from storage.catalog_store import open_catalog
from storage.ingest_data.product_partitions import dataset_variant_identity
from storage.ingest_data.standardize import prepare_source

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

    def timestamps(self):
        """Use the same full provider days for approval estimates and download verification."""
        frequency = FREQUENCIES[self.selector["temporal_resolution"]]
        return pd.date_range(self.start, self.end + timedelta(days=1), freq=frequency, inclusive="left")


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
    definition = settings.name_docs[request.repository][request.dataset]
    with xr.open_dataset(path) as source:
        data, _, _ = prepare_source(source, variable=request.selector["variable"])
        if not np.array_equal(data.timestamp.values, request.timestamps().values):
            raise ValueError(f"Incomplete time coverage in {request.collection}")
        if request.dataset == "carra_height":
            region = request.selector["additional_parameters"]["region"]
            if (data.sizes["y"], data.sizes["x"]) != CARRA_DOMAINS[region][:2]:
                raise ValueError("Incomplete CARRA regional grid in download")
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


def _variable_key(record, settings):
    definition = settings.name_docs[record["repository"]][record["dataset"]]
    return dataset_variant_identity(record)[0], definition["variables"][record["variable"]]


def registered_grids(settings):
    """Index each managed variable's original grid and timestamp phase across all tiles."""
    with open_catalog(settings) as catalog:
        return {(domain_key(r), r["dataset_variant_id"], r["variable"]): r
                for r in catalog.variables()}


def provider_grid(record, settings, registered):
    """Check compatibility before transfer and return the registered template and ERA5 axes."""
    domain = domain_key(record)
    previous = registered.get((domain, *_variable_key(record, settings)))
    era = record["dataset"] == "era5_single_level"
    if previous and (previous["phase_seconds"] or previous["temporal_resolution"] != record["temporal_resolution"]
            or previous["spatial_resolution"] != record["spatial_resolution"]
            or previous["aggregation"] != record["aggregation"]):
        raise ValueError("Provider sampling or aggregation conflicts with the registered variable")
    template = previous or next((r for (k, _, _), r in registered.items() if k == domain), None)
    if not template:
        return None, era5_axes() if era else None
    gid = template["grid_id"]
    if not era:
        if template["grid_type"] != "projected":
            raise ValueError("CARRA requires a projected provider grid")
        return gid, None
    with xr.open_dataset(settings.grids_dir / f"{gid}.nc") as grid:
        axes = grid.latitude.values, grid.longitude.values
    if not all(np.array_equal(axis, full) for axis, full in zip(axes, era5_axes())):
        raise ValueError("Registered grid is incompatible with the global ERA5 grid")
    return gid, axes


def merge_policies(records, settings):
    """Apply the union of levels for a variable to every shard in the batch."""
    with open_catalog(settings) as catalog:
        saved = {(r["dataset_variant_id"], var): policy
                 for r in catalog.datasets() for var, policy in r["variables"].items()}
    levels, unique = {}, {}
    for record in records:
        key = _variable_key(record, settings)
        native = record["temporal_resolution"]
        if key not in levels:
            levels[key] = list(product_policy(saved[key], native, settings)) if key in saved else []
        levels[key].extend(product_policy(record, native, settings))
        identity = stable_128_bit_id({k: v for k, v in record.items() if k != "levels"})
        unique[identity] = record
    merged = {k: [level.to_dict() for level in union_levels(items)] for k, items in levels.items()}
    return [dict(r, levels=merged[_variable_key(r, settings)]) for r in unique.values()]


def _plan_batch(records, settings):
    """Expose actual provider extents and estimate payload and storage before approval."""
    queued = {r.get("request_id") for r in _read_jsonl(settings.downloaded_data_)
              if all(Path(p).exists() for p in r["file_paths"])}
    planned, estimates = {}, {}
    registered = registered_grids(settings)
    groups = {}
    for record in merge_policies(records, settings):
        key = _variable_key(record, settings)
        for req in plan_requests(record, settings):
            if req.request_id in planned:
                continue
            planned[req.request_id] = req
            area = tuple(req.parameters.get("area", ()))
            groups.setdefault((key, area), (record, []))[1].append(req)

    charged = set()
    for record, requests in groups.values():
        gid, _ = provider_grid(record, settings, registered)
        geometry = domain_key(record)
        costs = estimate_provider_requests(record, requests, settings,
                                           reuse_grid=bool(gid) or geometry in charged,
                                           reuse_catalog=bool(charged) or settings.catalog_db.is_file())
        charged.add(geometry)
        for req, (observations, transfer, added) in zip(requests, costs, strict=True):
            estimates[req.request_id] = dict(
                request_id=req.request_id, dataset=req.dataset, variable=req.variable,
                parameters=req.parameters, queued=req.request_id in queued, grid_id=gid,
                observations=observations,
                download_bytes=0 if req.request_id in queued else transfer,
                storage_bytes=added,
            )
    return planned, estimates


def describe_requests(records, settings):
    """Use the same provider file sizes for the approval prompt and the actual batch."""
    _, estimates = _plan_batch(records, settings)
    return list(estimates.values())


def retrieve_requests(records, settings, *, client=None, transfer_sizes=None):
    """Return requested IDs and optionally record bytes for files fetched in this batch."""
    planned, estimates = _plan_batch(records, settings)
    budget = storage_budget(settings)
    estimated = sum(item["download_bytes"] for item in estimates.values())
    reason = budget.blocking_reason(
        estimated, sum(item["storage_bytes"] for item in estimates.values())
    )
    if reason:
        raise ValueError(reason)
    transferred = 0
    for key, request in planned.items():
        if estimates[key]["queued"]:
            continue
        size_estimate = estimates[key]["download_bytes"]
        if transferred + size_estimate > budget.download_limit_bytes:
            raise ValueError("Download limit would be exceeded by the next provider file. "
                             "Verified data remain queued.")
        if size_estimate > shutil.disk_usage(settings._downloaded).free:
            raise ValueError("Insufficient free disk space for the next provider file")
        with TemporaryDirectory(dir=settings._downloaded) as directory:
            path = Path(directory) / "verified.nc"
            size = EXECUTORS[request.repository].run(request, path, settings, client=client)
            _verify(path, request, settings)
            final = settings._downloaded / f"{uuid4().hex}.nc"
            path.replace(final)
            row = dict(
                request.selector,
                request_id=key,
                file_paths=[str(final.resolve())],
            )
            append_downloaded_record(settings.downloaded_data_, row)
            ledger = settings.products_dir.parent / "transfers.jsonl"
            with ledger.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(dict(at=datetime.now(timezone.utc).isoformat(),
                                             request_id=key, bytes=size)) + "\n")
            transferred += size
            if transfer_sizes is not None:
                transfer_sizes[key] = size
            if transferred > budget.download_limit_bytes:
                raise ValueError("Download limit exceeded. Verified data remains queued.")
    return tuple(planned)
