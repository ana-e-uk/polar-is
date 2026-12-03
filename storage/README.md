# POLAR-IS storage details

## storage

**`bucket_lookup.py`** maps buckets to grids.

**`catalog.py`** describes the grid catalog.

**`grid_topology.py`** helpers for working with grids.

**`space_containers.py`** defines buckets.


## data/

This directory only exists in computers that have data managed by POLARIS. The CLI operates without this directory.

**`data_to_manage.json`** optionally lists the data you want to download or already have in local storage. Every request requires these fields:


```text
repository                 repository key from config.yaml
dataset                    dataset key from config.yaml
variable                   requested source variable name
spatial_resolution         native spatial resolution
temporal_resolution        declared native cadence
additional_parameters      dataset-variant parameters, or {}
```

**`downloaded_data.jsonl`** is the confirmed local data. It has one object per line with the same metadata as `data_to_manage.json` plus `file_paths`, a nonempty list of absolute paths to one logical source dataset.

```text
file_paths
repository
dataset
variable
spatial_resolution
temporal_resolution
time information
region/coordinates
additional parameters
```

**`datasets.jsonl`** stores dataset metadata.

**`grids.jsonl`** keeps `grid_id` for each grid. A per-grid [bucket lookup](../data/data/bucket_lookup/) maps the shared geographic buckets to rectangular windows on that grid.

**`metadata.jsonl`** is the shared product index that stores information of all products: relative paths, time ranges, coarseness, and other metadata.

**`query_log.jsonl`** stores information about each accepted job from both the web interface and the command-line interface.

**Structure of storage/data/**
```text
data/
├── data_to_manage.json (optional)
├── bucket_lookup/<grid_id>.jsonl
├── catalogs/
|   ├── datasets.jsonl
|   ├── grids.jsonl
|   └── grids/<grid_id>.nc
├── products/
|   └── <dataset_variant>/
|       └── <variable>/
|           └── <time-unit>/
|               └── coarsen_<factor>/
|                   └── *.nc
├── tmp/
|   ├── downloaded/
|       └── downloaded_data.jsonl
|   ├── query_results/
|   └── standardized/
├── metadata.jsonl
└── query_log.jsonl
```

## ingest_data/

`ingest_data.py` is the driver for ingesting data. This driver has the following steps:
1. **Define the `data/` directory** with empty directories that will store the catalogs, grids, and products of your data.
        ```text
        data/
        ├── bucket_lookup/
        ├── catalogs/
        ├── products/
        ├── tmp/
        |   ├── downloaded/
        |       └── downloaded_data.jsonl
        ```
   * Checks `storage/data` has enough storage
   * Estimated peak ingestion size of storage is 2.5x size of raw files
   * Use `--disk-space-multiplier VALUE` to edit this number 
2. **Donwload data** requested in `data_to_manage.json` or check local data exists. Adds data to `download_data.jsonl` when data is confirmed to be in storage.
   * Checks data defined in records are local and supported by code. 
3. **Ingest the data** into POLARIS.
   * Standardize all sources and verify one standardized file per `data_downloaded.jsonl` record.
   * Build products, shared catalogs, grid assets, and bucket lookups.
   * Avoid running `standardize` and `aggregate_data` separately because they don't check results, capacity, etc..

    ```bash
    python -m storage.ingest_data.standardize
    python -m storage.ingest_data.aggregate_data
    ```


Run with command:

```bash
.venv/bin/python -m storage.ingest_data.ingest_data
```

* For long runs, invoke the command from `tmux`, `screen`, or a scheduler. 
* Use `--data-to-manage PATH` for a nondefault request file 
* The driver creates `storage/data/tmp/ingest_data.lock` atomically and holds it
through final verification. If a process is killed without releasing the lock, inspect its recorded host and process ID, confirm that it is no longer running, and only then remove the stale lock file.

## query_data/

A query can be made using a CLI and a web interface. Both interfaces use the job service in `query_service.py` and `job_service.py`. 

A query can be limited by estimated query duration and size, etc. (see [api.md](api/documentation/api.md)).

POLARIS query path is split into planning and execution. Planning validates the query, then uses the dataset, partition, and bucket info to determine how to answer the query. The execution stage follws the query plan and returns the result to the user.

**`query_data.py`** defines the query validator and query planner.
* Required input:
    * Canonical variable name
    * Geographic bounding box
    * Start and end time
    * Exact time unit: Source, Hour, Day, Month, or Year
    * Exact spatial coarseness factor: 1, 2, or 4
    * Query function
    * Aggregation method
    * Predicate and value for filtering queries
* Optional input:
    * Repository and dataset filters
    * Additional dataset parameters
* Query planner steps:
    1. Find coarse geographic buckets intersecting the requested bounding box.
    2. Filters index records by variable, filters, product, time overlap, and grid.
    3. Intersects bucket windows with partition grid windows.
    4. Groups matching partitions by dataset variant, variable, grid, and product.
    5. Estimates bucket/time coverage and emits warnings for gaps.

**`executor.py`** executes the job (query).
1. Loads the canonical grid once per process/file version.
2. Reconstructs the selected product grid at the requested coarseness.
3. Uses bucket windows as a coarse spatial filter.
4. Calculates an exact latitude/longitude cell mask before opening product data.
5. Opens only matching time partitions.
6. Slices by timestamp and y/x window.
7. Loads only the required statistics.
8. Masks cells outside the exact geographic region.
9. Concatenates multiple time partitions and removes duplicate timestamps.
10. Produces one output group per matching dataset variant/grid.
