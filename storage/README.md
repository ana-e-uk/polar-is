# POLAR-IS storage details

## storage

**`bucket_lookup.py`** maps buckets to grids.

**`catalog.py`** describes the grid catalog.

**`grid_topology.py`** helpers for working with grids.

**`space_containers.py`** defines buckets.


## Fresh v1 ingestion

Use a new storage root. The existing local store is never migrated. All catalog
and aggregation versions start at 1. Paths come from `config.yaml`. A first run
can start without `storage/data` by keeping both inputs outside that directory.

### Local data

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

Create `local.jsonl` with a JSON object per line. Use absolute file paths. Multiple
files in one row must be adjacent in time and describe the same grid and units.
Polaris checks units before concatenating files and across records for each
variant and variable. Convert units before ingestion. Separate rows can cover
different batches of a series.

```json
{"repository":"copernicusclimatedatastore","dataset":"era5_single_level","variable":"tp","spatial_resolution":0.25,"temporal_resolution":"1H","additional_parameters":{},"file_paths":["/absolute/path/precipitation.nc"]}
```

Run from the project root.

```bash
.venv/bin/python -m storage.ingest_data.ingest_data --data-to-manage ./data_to_manage.json --downloaded-manifest ./local.jsonl
```

External manifest inputs are preserved. Files placed directly in the managed
`tmp/downloaded/downloaded_data.jsonl` queue are **consumed after standardization**
unless marked `"keep_source": true`. Only selected queue records are consumed.
The default management file is `storage/data/data_to_manage.json`. Without one,
the driver processes the local queue using explicit row policies or an already
registered variable policy.

The first six fields above select source data. Additional selectors must match
the corresponding manifest fields. The policy fields `levels` and `aggregation`
are independent of the downloaded file metadata. Set all variant parameters,
including height and region when relevant. A new variable requires a mapping
in `name_docs`. Each variant and canonical variable has fixed aggregation,
native resolution and units. The persisted list of levels can grow.

To add hourly storage to a daily policy, supply the hourly observations and
include `{"space":"source","time":"hour"}` in the request's `levels`. Polaris
unions the requested levels with those in the catalog, including requests
sharing a download. Future batches keep both levels. Replaying a previously
ingested hour fills a missing hourly product without counting it twice in daily
statistics. Older hours that were never retained still require their original
samples. The product index records actual availability at each level. Omitting
a level from a later request does not remove it.

### Remote retrieval

Install the optional adapters and configure the CDS client with your credentials
outside this repository. Accept applicable dataset terms at the provider.

```bash
.venv/bin/python -m pip install -e '.[remote]'
.venv/bin/python -m storage.ingest_data.ingest_data --data-to-manage ./data_to_manage.json
```

For remote acquisition add a `remote` object to a policy record, for example
`"remote": {"start":"2020-02-28","end":"2020-03-01","coordinates":[10,12,70,72]}`.
The command requests inclusive UTC days. It splits by calendar month and
maps ERA5 coordinates in west, east, south, north order to native quarter-degree
indices. Requests can cut across hierarchy cells. Omit coordinates for the global
grid. Requests spanning the 0° seam may require two files. The request planner
returns actual provider parameters before transfer. Successful shards are
verified and queued individually so a failed transfer can be retried.

ERA5 single levels use 1H data. CARRA height analyses use 3H data, spatial
resolution 2.5, variable `temperature` or `pressure`, and parameters such as
`{"height":"15m","region":"west"}`. CARRA requires a complete east or west
domain and uses GRIB conversion through cfgrib. NASA and NOAA have no remote
adapter here. Supply supported local inputs through the manifest.

### Hierarchy and continuation

* Spatial `source` means factor 1. Other factors use `coarsen-N` from the configured
  supported factors. Temporal `source` preserves the native timestamps. Hour, day,
  month and year are calendar levels and cannot be finer than the native cadence.
  Weekly input is unsupported. Only specified pairs are published.
* A **day** groups UTC timestamp labels from 00:00 inclusive to the next 00:00
  exclusive. For hourly data this means 00:00 through 23:00 for every variable,
  including in Combined. Month and year boundaries follow the same convention.
  ERA5 hourly precipitation is labelled by the end of its interval. A Polaris
  daily sum includes the previous day's final hour and excludes the final hour
  ending at the following midnight. Use this distinction when comparing with
  physical midnight-to-midnight totals.
* `average` uses equal weights across time and canonical cell areas across space.
  `accumulated` sums valid observations across both dimensions. All-missing
  support yields a missing result. Supply interval amounts, never running counters.
* A continuation must match the variant, units, cadence, timestamp phase and
  canonical grid. Polaris checks new series across all incoming shards. Later
  batches may have gaps or span month and year boundaries.
* A local file represents a complete grid unless its manifest record supplies
  a full `grid_template` path. Use the same template for each crop. Projected
  crops also need native `grid_y_start` and `grid_x_start`. Any crop within the
  grid is valid, including a single source position.
* A source position `(y, x)` belongs to `(y // N, x // N)` at `coarsen-N`.
  Both factors 2 and 4 start at the original source origin. Stable tile
  boundaries come from the full grid's bucket edges rounded down to a common
  multiple of the supported factors. Only the outer grid edge can shorten a
  hierarchy cell. Projected bucket rectangles can overlap, but each native
  position belongs to one tile. A product file may omit empty outer rows and
  columns. Its index records the actual stored bounds. Keep the bucket grid and
  supported factors fixed for a store. A variable's policy can add any level
  from those factors at any time.
* Within a batch, the last manifest record wins at each overlapping source
  position and timestamp, including a downloaded NaN. Polaris combines all
  shards of a tile before creating estimates. A later download replaces
  observations at the same spatial and temporal resolution and fills gaps.
  Existing coarser estimates and their coverage stay fixed, even after a full
  finer download. For example, adding hours for January 1 and 2 leaves the
  existing daily files for both days intact. A new coarser cell uses available
  native positions with complete time sequences. An estimate first created
  from partial spatial coverage can therefore differ from a one-batch estimate.
* A daily estimate requires all 24 hourly or eight three-hourly labels per
  position. A month or year requires each expected day or native calendar label
  at that position. Unfinished cells keep temporary samples for overlap
  replacement until the day is complete. Scientific NaNs count as acquired
  labels and remain excluded from numerical sums, weights and extrema.

### Key ingestion functions

| Function | Purpose |
|---|---|
| `ingest_data.check_data` | Checks the grid, variable policy and timestamp consistency before consuming queued files. |
| `windows.bucket_parts` | Selects fixed, nonoverlapping tiles and the part of the crop inside each one. |
| `incremental.ingest_batch` | Groups source observations by tile and month before deriving products. |
| `incremental._update_support` | Merges unfinished days and tracks revisions only for changed daily inputs. |
| `incremental.publish_calendar` | Builds daily, monthly and yearly estimates from temporally complete native cells. |
| `product_partitions._merge_cells` | Updates native peers and fills empty derived cells while retaining existing estimates. |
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

The product index includes a stable logical partition ID, revision, byte size,
native grid window with exclusive stops, actual cadence, inclusive time runs,
stored fields, aggregation and stale flag. Product time bounds are labels.
Time runs and spatial bounds describe candidate coverage. Check individual cells
with `spatial_coverage_percent(product, row)` from `storage.hierarchy`, passing
the complete NetCDF partition and its index row. An omitted `polaris_covered_count`
means every indexed cell is fully acquired. Otherwise this field stores the
number of distinct native positions contributing to each cell and timestamp,
using one byte per cell at the configured factors. The denominator follows from
the factor and clipped grid bounds. Three of four positions means 75% regardless
of latitude. Zero means the cell was absent. A positive count can still accompany
a missing scientific value. Coverage describes the observations used when the
estimate was created.

Factor-1 Source and Hour products store the original field. Other products store
weighted sums and weights or sums and counts, along with native extrema. Combined
products also include the maximum contributor count. Each target position with
positive remapped acquisition coverage counts as one position. Never use stale
combined partitions.

The ingestion lock serializes writers. Capacity preflight defaults to 2.5
times raw input bytes. Adjust `--disk-space-multiplier` for larger hierarchies.
Products are staged using same-filesystem hard links to unchanged files.
Publication checks the staged catalog first and replaces the product index last.
Keep readers idle during publication. A hard process kill may require manual
inspection of the recorded lock owner and staging directory. After a failed
aggregation with a complete standardized checkpoint, correct its cause and retry
with `.venv/bin/python -m storage.ingest_data.ingest_data --resume`.

### Automatic combination

With `combined_dataset.enabled` (the default), a successful ingestion or
`--resume` automatically starts a separate combination after publishing and
verifying the source batch. The writer lock covers both steps. A combination
failure leaves the sources published and affected old products stale.
Correct the cause and retry combination alone with

```bash
.venv/bin/python -m storage.ingest_data.combine_data
```

Combination waits until the configured target grid has been ingested. It discovers compatible
variables from stored series. It groups observations with matching physical
parameters and units, treating region and domain as geographic footprints.
A day needs at least two overlapping source variants. The configured daily
threshold (default 75%) applies to distinct acquired timestamps at each native
position. At the default, a cell with fewer than 18 hourly labels contributes
no footprint. The same threshold applies separately to valid observations.
Raising the threshold can withdraw an existing day and its dependent calendar
products on the next run. Adding finer products alone preserves daily revisions
and skips recombination. A changed daily source or combination policy triggers
another calculation of the affected days. A covered cell can have a scientific
missing value, and a single valid contributor suffices. Each source supplies a daily mean or daily sum, followed
by the configured weighted mean across available sources. Different grids require
xESMF with ESMF/ESMPy. Averages use bilinear remapping and cell totals use
conservative remapping of densities, converted back to target cell totals.

Ingestion marks affected partitions stale even while combination is disabled.
The next automatic or manual run updates changed days and their dependent
calendar products.
The current access implementation still requires exact product matches. The
new support metadata and aggregation helpers are for the subsequent access phase.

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
