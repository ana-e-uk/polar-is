# POLAR-IS storage details

## storage

**`bucket_lookup.py`** maps buckets to grids.

**`catalog.py`** describes the grid catalog.

**`grid_topology.py`** helpers for working with grids.

**`space_containers.py`** defines buckets.


## data/

This directory only exists in computers that have data managed by POLARIS. The CLI operates without this directory.

**`downloaded_data.jsonl`** includes:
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
Data ingestion driver `ingest_data.py` has four main parts:

0. Populate the `data/` directory if it does not exist.

1. Download/add *source* data to storage.
    * **Method 1:** Manually add data to the storage and add its information to `downloaded_data.jsonl`.
    * **Method 2:** Provide a `data_to_manage.json` file specifying: the repository, dataset, variable, time range, spatial range (including height or similar parameter if needed), and the expected finest resolution needed for that variable. POLAR-IS will use this to download data and populate `download_data.jsonl`.
        * You must have access to the repositories you request data from. For example, for the Copernicus Climate Data Store, you need an API key and url in your home directory in `.cdsapirc`.
    ```bash
    python -m storage.ingest_data.get_remote_data
    ```
2. Standardize *source* files.
    * **Dimensions are renamed** to the internal convention `timestamp, y, x` and coordinates to `latitude, longitude, projection_y, projection_x`.
    * **Coordinates are validated**: convert longitude to [0,360), sort rectilinear latitude/longitude axes. 
    * **Source variable names are mapped** to canonical POLAR-IS variable names in `config.yaml`.
    * **Reusable grid topology** is added:
        * Dataset grid is identified or defined (if new). Grids are cataloged by `catalog.py`.
        * Bucket lookup files are computed for new grids.
    ```bash
    python -m storage.ingest_data.standardize
    ```
3. Build data *prducts*.
    * **Product policy** is defined in `product_policy` function in `aggregate_data.py` and spatial/temporal aggregate methods in `config.yaml`.
        * Currently: Source is kept at a spatial coarseness factor of 1, temporal products are strictly coarser than the source resolution. Factor 2 coarseness is computed for Month and Year. 
    * **Spatial coarsening** is done in native projections.
    * **Temporal aggregation** only builds temporal products coarser than the source temporal resolution.
    * **Sufficient statistics** are used to calculate cell-area-weighted means.
    * **Products are split** by time only: Source, Hour, and Day into monthly files; Month and Year into yearly files. 
    ```bash
    python -m storage.ingest_data.aggregate_data
    ```
4. OPTIONAL: Build a Combined dataset
    * **Combine standardized datasets** steps:
        a. aggregate to the temporal resolution if >= 75% of expected source observations are present.
        b. regird data from (a) to the target grid using xESMP bilinear interpolation and *keep weight files to reuse*.
        c. compute weighted mean using available sources at each cell.
        * Currently: data is combined into a spatio-temporal resolution of 0.5 degrees, Daily (using ERA5's rectilinear grid). 
    * **Store number of contributing datasets** for each time/cell as `source_count`.
    ```bash
    python -m storage.ingest_data.combine_data
    ```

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
    * Exact spatial coarseness factor: 1, 2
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
