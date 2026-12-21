# POLAR-IS storage details

## Storage overview

**`bucket_lookup.py`** maps buckets to grids.

**`catalog.py`** describes the grid catalog.

**`grid_topology.py`** helpers for working with grids.

**`space_containers.py`** defines buckets.


## Ingest data

Create `data_to_manage.json` with one record per source variable. A single object,
a list or an object containing a `records` list is accepted.

```json
{
  "repository": "copernicusclimatedatastore",
  "dataset": "era5_single_level",
  "variable": "tp",
  "spatial_resolution": 0.25,
  "temporal_resolution": "1H",
  "additional_parameters": {},
  "aggregation": "accumulated",
  "levels": [
    {"space": "source", "time": "day"},
    {"space": "coarsen-2", "time": "day"},
    {"space": "coarsen-4", "time": "year"}
  ]
}
```

Create `local.jsonl` with a JSON object per line. Use absolute file paths. Multiple files in one row must be adjacent in time and describe the same grid and units.

```json
{"repository":"copernicusclimatedatastore","dataset":"era5_single_level","variable":"tp","spatial_resolution":0.25,"temporal_resolution":"1H","additional_parameters":{},"file_paths":["/absolute/path/precipitation.nc"]}
```

Run from the project root.

```bash
.venv/bin/python -m storage.ingest_data.ingest_data --data-to-manage ./data_to_manage.json --downloaded-manifest ./local.jsonl
```

The default management file is `storage/data/data_to_manage.json`.

Set all variant parameters, including height and region when relevant. A new variable requires a mapping in `name_docs`. Each variant and canonical variable has fixed aggregation, native resolution and units. The persisted list of levels can grow.

To add hourly storage to a daily policy, supply the hourly observations and include `{"space":"source","time":"hour"}` in the request's `levels`. Polaris unions the requested levels with those in the catalog, including requests sharing a download.

### Remote Credentials

Install the optional adapters and configure the remote repository credentials.
* For example: the Copernicus Climate Data Store client expects your credentials outside the project repository, and you must accept applicable dataset terms at the provider.

```bash
.venv/bin/python -m pip install -e '.[remote]'
.venv/bin/python -m storage.ingest_data.ingest_data --data-to-manage ./data_to_manage.json
```

To request data remotely: add `remote` object to a policy record `"remote": {"start":"2020-02-28","end":"2020-03-01","coordinates":[10,12,70,72]}`
* Days are inclusive UTC
* Coordinates: west, east, south, north


### Data hierarchy and ingestion overview

* Spatial `source` means factor 1. Other factors use `coarsen-N` from the configured supported factors.
* Temporal `source` preserves the native timestamps. Hour, day, month and year are calendar levels generated if they are coarser than the native cadence.
* A **day** groups UTC timestamp labels from 00:00 inclusive to the next 00:00 exclusive. Month and year boundaries follow the same convention.
* `average` uses equal weights across time and canonical cell areas across space. `accumulated` sums valid observations across both dimensions. All-missing support yields a missing result.
* Adding to data in storage must match the variant, units, cadence, timestamp phase and canonical grid.
* Variables share a full grid per dataset domain. An ERA5 crop uses global quarter-degree indices. CARRA uses the full east or west regional grid. For other local crops supply the same full `grid_template` in every manifest record. Projected crops also need native `grid_y_start` and `grid_x_start`.
* A source position `(y, x)` belongs to `(y // N, x // N)` at `coarsen-N`.
* A download can replace observations at its own resolution. Complete coarser cells stay unchanged. A new coarse estimate records the fraction of native positions acquired. Once complete inputs cover that cell, Polaris replaces the partial estimate. Intermediate partial updates leave it alone.
* A daily estimate requires all points per position (e.g. 24 hourly or eight three-hourly). A month or year requires each expected day or native calendar label. Unfinished cells keep temporary samples for overlap replacement until the day is complete.
* Scientific NaNs count as acquired labels and remain excluded from numerical sums, weights and extrema.
* Factor-1 Source and Hour products store the original field. Other products store weighted sums and weights or sums and counts, along with native extrema. Combined products also include the maximum contributor count.
* `--disk-space-multiplier` sets the size limit for data ingestion.
* If an aggregation fails but has a complete standardized checkpoint, fix and retry with `.venv/bin/python -m storage.ingest_data.ingest_data --resume`.


### Key ingestion functions

| Function | Purpose |
|---|---|
| `ingest_data.check_data` | Checks the grid, variable policy and timestamp consistency before consuming queued files. |
| `windows.bucket_parts` | Selects fixed, nonoverlapping tiles and the part of the crop inside each one. |
| `incremental.ingest_batch` | Groups source observations by tile and month before deriving products. |
| `incremental._update_support` | Merges unfinished days and tracks revisions only for changed daily inputs. |
| `incremental.publish_calendar` | Builds daily, monthly and yearly estimates from temporally complete native cells. |
| `product_partitions._merge_cells` | Updates native peers, fills gaps and promotes partial estimates when complete. |
| `hierarchy.spatial_coverage_percent` | Computes the acquired percentage from the indexed grid bounds and optional counts. |
| `combine_data._combine` | Checks the combination policy and daily revisions to skip unchanged days. |

### Storage and recovery

| Path under the configured data root | Content |
|---|---|
| `catalogs/datasets.jsonl` | Variant identity and canonical variable policies |
| `catalogs/grids.jsonl` and `catalogs/grids/` | Full canonical grids, mapping and area |
| `bucket_lookup/` | Geographic bucket to native grid windows |
| `products/` and `metadata.jsonl` | Selected NetCDF partitions and product index |
| `support/series.jsonl` and `support/<series_id>/` | Acquired labels, daily revisions, monthly statistics and unfinished observations |
| `tmp/standardized/` | Checkpoint for the current batch |
| `query_log.jsonl` | Existing accepted-query log |


### Automatic combination

With `combined_dataset.enabled` (the default), a successful ingestion or
`--resume` automatically starts a data combination run. At each position and day, a weighted mean requires at least two distinct datasets providing the same variable with compatible units, aggregation and physical selectors. Overlapping regions of one dataset count once. The default threshold is 75% of each dataset’s expected daily observations. A location with enough acquired labels but insufficient valid values stays missing. The target grid can exist independently of observations on that grid.

To retry a failed combination, resolve the error and run

```bash
.venv/bin/python -m storage.ingest_data.combine_data
```

## Query access

The CLI and browser use the same [job API](../api/README.md#job-api).
* `query_data/query_data.py` validates the dataset, variant parameters, variable, region and hierarchy.
* `Source` uses the native cadence.
* Time bounds select inclusive UTC labels.
* A day starts at midnight and contains hourly labels 00 through 23. A month or year starts on its first day. Selecting a calendar label includes its entire period even if the end date names only the first day.

### Query planning and execution

1. Select requested cell centers inside the full domain. An entirely outside query returns no data. Expand candidate bucket windows to the edges of the selected cells and check actual labels and acquisition counts.
2. Prefer complete coarse cells along the axis the operation collapses. A full day from a three-hourly source can end at 21:00 UTC. Check all native labels, including any timestamp offset. A finer replay leaves complete parent answers usable. Cross-level filtering by extrema requires evidence that the inputs still agree.
3. Combine contiguous runs within each file. Average variables use valid observation counts and cell area. A daily mean with 12 valid hourly observations receives half the weight of a complete day at equal area. Accumulated variables use sums.
4. For remaining gaps, check retained daily statistics and unfinished observations. A Combined query checks published Combined products and their retained summaries first. It can then combine eligible local sources for missing days without writing new products. A query naming a source stays on that source.
5. Propose only missing inputs. Combined downloads require explicit entries in `access.combined_sources` and a possible second contributor at that position and time. ERA5 transfers whole UTC days and CARRA transfers whole domains. Recheck before download and plan again after ingestion.

Find queries return the passing values and their coordinates. For means and sums, filter comparisons treat differences within 64 times double-precision machine epsilon relative to the threshold as equal. This keeps rounding from changing matches after area weighting. Minima and maxima use direct comparisons.

The NetCDF reader loads small fields in one call, uses a bounding slice for
compact selections and groups sparse reads by compressed chunk. Tune
`access.netcdf_reads` in `config.yaml`. To compare the strategies on temporary
compressed files and check their numerical agreement, run
`.venv/bin/python tests/benchmarks/benchmark_netcdf_reads.py`.

### Storage and download limits

The defaults in `config.yaml` apply to the query service, monitor and ingestion.

```yaml
access:
  total_storage_bytes: null
  storage_limit_percent: 75
  download_limit_percent: 10
  query_download_limit_percent: 20
  half_life_days: 30
```

- With `total_storage_bytes: null`, Polaris computes the capacity of the filesystem containing the managed data directory. To reserve a specific allocation for Polaris, put its size in bytes here. For example, `100000000000` sets a 100 GB base for both calculations.
- The storage limit is 75% of that total. Managed data include products, catalogs, indexes, support and regridding assets. Logs, temporary files and query results are excluded.
- Interactive queries may download up to 20% of the total minus current managed bytes per approved batch. The monitor and ordinary ingestion use 10% of that same base. Optional `storage_bytes` and `download_bytes` ceilings can lower the limits.
- The 30-day half-life controls query weighting only.
- Polaris also checks actual filesystem free space before a provider request and before standardization. A configured allocation does not reserve disk space at the operating system level.
- A retry reuses queued files without downloading them again. The `transfers.jsonl` log records file sizes.

### Query monitor

Run from the repository root and inspect the JSON before approving its exact ID. The plan includes the configured policy, calculated limits, current storage and projected download and storage sizes.

```bash
.venv/bin/python -m polaris.services.query_monitor propose plan.json
.venv/bin/python -m polaris.services.query_monitor apply plan.json --approve "REVIEWED_ID"
```

The top-level `requests` list counts each provider file once. The approved `records` include all selected retention levels for each variable.

Proposals use all valid logged queries, including unmet requests, with weight `2 ** (-age_days / half_life_days)`. The default half-life is 30 days. The monitor evaluates:
* The actual levels used.
* Missing downloads that can be added given remaining storage.
* Combined products and each variable's last stored level.

### Changing storage

1. **Removal** deletes only the storage levels identified in an approved
   monitor plan and updates their catalog entries. For example, a plan
   could remove an hourly copy while keeping the daily product. The monitor
   preserves support data used for future ingestion and combination.
2. **Ingestion** checks the new files, converts them to Polaris conventions
   and builds the requested storage levels.
3. **Combination** recomputes affected Combined results from compatible
   sources after source ingestion succeeds.
