# POLAR-IS storage

POLARIS orgainzes environmental data so queries can retrieve observations efficiently across different datasets, geographic regions, time intervals, and resolutions.

During ingestion, POLARIS standardizes incoming observations, precomputes selected aggregates, and stores the resulting products in spatial and temporal partitions.

During query processing, POLARIS uses metadata and geographic indexes to identify which partitions contain the required information.

## Storage concepts

### Repositories and datasets
In this documentation, a **repository** is an organization or service that provides environmental data. A **dataset** is a collection of observations available through that repository.

For example, Copernicus Climate Data Store provides both ERA5 and CARRA.

A **dataset variant** identifies a dataset together with its additional parameters. CARRA temperature at 15 m in the eastern domain and CARRA temperature at 30 m in the eastern domain represent different variants.

### Variables
A variable identifies a physical quantity, such as temperature, pressure, or precipitation.

Different repositories may use different names for the same quantity. POLARIS uses a **canonical variable name** to provide a consistent representation across datasets.

| Source variable | Canonical variable |
|---|---|
| `t2m` | `2m_temperature` |
| `sst` | `sea_surface_temperature` |
| `sp` | `surface_pressure` |
| `tp` | `total_precipitation` |

These mappings are defined in `config.yaml` under `name_docs`.

### Data girds
A **data grid** defines the geographic locations of a dataset's spatial cells.

POLARIS supports datasets with different grid structures. ERA5 uses regular latitude/longitude grid, while CARRA uses a projected grid.

A **canonical gird** represents the full spatial domain of a dataset. Observaitons covering smaller regions retain their positions within that grid.

This allows POLARIS to align overlapping downloads and conbine observations received at different itmes.

### Buckets
A **bucket** is a geographic region used to narrow spatial searches across datasets.

POLARIS divides the Earth into a common latitude/longitude grid. Each dataset maintains a lookup that maps these geographic buckets to the corresponding portions of its own data grid.

The default bucket configuration is defined in `config.yaml`.
```yaml
container_grid:
  lon_min: 0
  lat_min: -90
  lon_size: 60
  lat_size: 30
```

This configuration creates geographic buckets spanning $60^{\circ}$ of longitude and $30^{\circ}$ of latitude. 

When a user selects a region, POLARIS identifies the overlapping buckets and uses their lookup records to locate candidate data. 

### Partitions
A **partition** is a physical NetCDF file containing a portion of a stored data product.

Partitions divide products along two dimensions.
* **Space.** Each partition covers a section of the dataset's grid.
* **Time.** Each partition covers a calendar period determined by its temporal resolution.

| Product resolution | Temporal partition |
|---|---|
| Source | Month |
| Hour | Month |
| Day | Month |
| Month | Year |
| Year | Year |

A query covering a small area and a short interval can read the relevant partitons without opening the entire dataset.

### Metadata
The product index is stored in `metadata.jsonl`. Each line describes one stored partition and includes information used to locate it.

| Metadata | Description |
|---|---|
| Dataset variant ID | Identifies the dataset and its parameters |
| Variable | Canonical variable name |
| Grid ID | Identifies the canonical spatial grid |
| Spatial bounds | Section of the grid covered by the partition |
| Temporal bounds | First and last timestamp labels |
| Coarseness factor | Spatial resolution |
| Temporal resolution | Time represented by each observation |
| Relative path | Location of the NetCDF file |

POLARIS searches this index before reading the observation files.

### Storage hierarchy
A **hierarchy level** is a combination of spatial and temporal resolutions.

For example, hourly temperature at $0.25^{\circ}$, daily temperature at $0.5^{\circ}$, and monthly temperature at $1^{\circ}$ represent three hierarchy levels of the same ERA5 variable.

POLARIS precomputes selected levels to reduce the work required by subsequent queries.

**Spatial hierarchy** 

Spatial resolution is expressed as a coarseness factor relative to the source grid.

| Spatial level | Factor | ERA5 example | CARRA example |
|---|---:|---:|---:|
| `source` | 1 | 0.25° | 2.5 km |
| `coarsen-2` | 2 | 0.5° | 5 km |
| `coarsen-4` | 4 | 1° | 10 km |

A factor of 2 groups neighboring cells into blocks of 2 × 2 source cells. A factor of 4 groups them into blocks of 4 × 4 source cells, with smaller blocks possible at grid boundaries.

```text
Source             Coarsen-2         Coarsen-4

□ □ □ □
□ □ □ □     →       □ □        →        □
□ □ □ □             □ □
□ □ □ □
```

Supported factors are defined in `config.yaml`.

**Temporal hierarchy**

Temporal aggregation groups observations into calendar intervals.

| Temporal level | Description |
|---|---|
| `source` | Original observation timestamps |
| `hour` | One value per hour |
| `day` | One value per UTC day |
| `month` | One value per calendar month |
| `year` | One value per calendar year |

POLARIS generates calendar levels that are coarser than the source sampling interval.

For example, hourly ERA5 data can produce daily, monthly, and yearly aggregates. Three-hourly CARRA observations cannot produce exact hourly observations.

#### Default hierarchy levels
When an ingestion policy omits levels, POLARIS uses the following defaults.

| Temporal resolution | Spatial factors | Observation years |
|---|---|---|
| Source | 1 | Current UTC calendar year |
| Source | 4 | All years |
| Hour | 2 | All years, when applicable |
| Day | 2 | All years, when applicable |
| Month | 1, 4 | All years, when applicable |
| Year | 2, 4 | All years, when applicable |


### Ingestion aggregation
Each managed variable has an aggregation policy describing how its observations should be combined when creating coarser products.

| Policy | Behavior | Examples |
|---|---|---|
| `average` | Averages valid observations over time and accounts for cell area across space | Temperature, pressure |
| `accumulated` | Sums valid observations across time and space | Snowfall, total precipitation |

Derived products retain information such as sums, weights, observation counts, and extrema. This information allows POLARIS to combine aggregates correctly during subsequent queries.

### Query aggregation
A query specifies how the requested data should be summarized.

```text
mean
min
max
sum
```

## Data ingestion
Ingestion adds observations to the POLARIS data store.

Data can come from existing local files or from a supported external repository.

```text
                  data_to_manage.json
                           │
              ┌────────────┴────────────┐
              │                         │
        Local manifest           Remote download
              │                         │
              └────────────┬────────────┘
                           │
                   Downloaded files
                           │
                       Validation
                           │
                    Standardization
                           │
                      Aggregation
                           │
                 Partitions and metadata
                           │
                   Dataset combination
```

| Stage | Purpose |
|---|---|
| Selection | Identify which variables, observations, and hierarchy levels to manage |
| Acquisition | Locate local files or retrieve data from a repository |
| Validation | Check the grid, timestamps, variables, units, and available disk space |
| Standardization | Convert incoming observations to common POLARIS conventions |
| Aggregation | Compute the selected spatial and temporal hierarchy levels |
| Storage | Write partitions and update catalogs and indexes |
| Combination | Update compatible Combined products |

### 1. Define management policy
Create a `data_to_manage.json` file describing the data POLARIS should manage.

The file accepts a single JSON object, a list of objects, or an object containing a records list.

Example management policy for ERA5 temperature.
```json
{
  "repository": "copernicusclimatedatastore",
  "dataset": "era5_single_level",
  "variable": "t2m",
  "spatial_resolution": 0.25,
  "temporal_resolution": "1H",
  "additional_parameters": {},
  "aggregation": "average"
}
```
**Management parameters**
| Parameter | Required | Description |
|---|---|---|
| `repository` | Yes | Registered repository identifier |
| `dataset` | Yes | Registered dataset identifier |
| `variable` | Yes | Source variable name recognized by the dataset mapping |
| `spatial_resolution` | Yes | Native spatial resolution |
| `temporal_resolution` | Yes | Native temporal sampling interval |
| `additional_parameters` | Yes | Parameters identifying the dataset variant, or `{}` |
| `aggregation` | Yes | `average` or `accumulated` |
| `levels` | No | Hierarchy levels to retain |
| `remote` | No | Instructions for retrieving observations from a provider |

Include `levels` to select which products should be stored.
```json
{
  "repository": "copernicusclimatedatastore",
  "dataset": "era5_single_level",
  "variable": "t2m",
  "spatial_resolution": 0.25,
  "temporal_resolution": "1H",
  "additional_parameters": {},
  "aggregation": "average",
  "levels": [
    {
      "space": "source",
      "time": "source",
      "years": ["current", 2025]
    },
    {
      "space": "coarsen-2",
      "time": "day"
    },
    {
      "space": "coarsen-4",
      "time": "month"
    }
  ]
}
```
This policy retains the following products.
- Native observations for 2025 and the current UTC year.
- Daily observations at 0.5° resolution.
- Monthly observations at 1° resolution.

### 2. Provide the source data

**Local files.** Create a JSON Lines file named `local.jsonl` with one record per line.

```text
{"repository":"copernicusclimatedatastore","dataset":"era5_single_level","variable":"t2m","spatial_resolution":0.25,"temporal_resolution":"1H","additional_parameters":{},"file_paths":["/absolute/path/2m_temperature_2025.nc"]}
```
The dataset identifiers must match the management policy.

Each record specifies the files containing the observations. Multiple files in the same record must share a grid and units and be adjacent in time.

**Remote repository.** Install the optional remote download dependencies.
```bash
.venv/bin/python -m install -e '.[remote]'
```

Configure the provider credentials outside the project repository and accept the applicable dataset terms.

Add a `remote` object to the management record.
```json
"remote": {
  "start": "2025-01-01",
  "end": "2025-01-31",
  "coordinates": [-50, -40, 65, 70]
}
```
### 3. Estimate time and storage before ingestion
Estimate the ingestion cost of a local NetCDF file
```bash
.venv/bin/python -m storage.ingest_data.estimate \
  --grid era5 \
  --file ~/Downloads/2m_temperature_2025.nc
```

For CARRA, select the appropriate domain.
```bash
.venv/bin/python -m storage.ingest_data.estimate \
  --grid carra-east \
  --file ~/Downloads/2m_temperature_carra_2025_east.nc
```

The estimator reads file informration and coordinates without loading the data or modifying the managed storage.

| Output | Meaning |
|---|---|
| `input_bytes` | Size of the original file |
| `estimated_added_bytes` | Estimated additional managed storage |
| `total_with_input_bytes` | Estimated managed storage plus one copy of the input |
| `estimated_seconds` | Estimated local ingestion time |
| `levels` | Predicted storage and observation counts for each hierarchy level |

Use --policy to estimate a specific management policy and --reuse-grid when the canonical grid and bucket lookup are already registered.

### 4. Run ingestion
From the project root, ingest the local files using the management policy and manifest.

```bash
.venv/bin/python -m storage.ingest_data.ingest_data \
  --data-to-manage ./data_to_manage.json \
  --downloaded-manifest ./local.jsonl
```

For remote acquisition, run the same driver with management policy containing `remote` instructions.

```bash
.venv/bin/python -m storage.ingest_data.ingest_data \
  --data-to-manage ./data_to_manage.json
```

New observations can be added to an existing dataset without rebuilding the entire store. 

If ingestion stops after a complete standardized checkpoint has been created, correct the underlying problem and resume aggregation.

```bash
.venv/bin/python -m storage.ingest_data.ingest_data --resume
```

## Dataset combination
POLARIS can combine observations from multiple datasets that measure the same physical variable.

For each day, POLARIS identifies compatible observations, checks their coverage, transforms them to a common target grid, and calculates a weighted mean. 

The default configuration is defined under combined_dataset in `config.yaml`.

| Parameter | Default | Purpose |
|---|---|---|
| `enabled` | `true` | Enable automatic combination |
| `target_dataset` | `era5_single_level` | Define the target grid |
| `temporal_resolution` | `1D` | Define the base temporal resolution |
| `minimum_daily_coverage` | `0.75` | Minimum daily observation coverage |
| `regridding_method` | `bilinear` | Regrid averaged variables |
| `accumulated_regridding_method` | `conservative` | Regrid accumulated variables |
| `default_weight` | `1.0` | Default contribution weight |
| `weights` | `{}` | Dataset-specific weight overrides |
| `levels` | Configured list | Hierarchy levels to store for Combined data |

Combination runs automatically after successful source ingestion. 

To retry combination independently, run the following command.

```bash
.venv/bin/python -m storage.ingest_data.combine_data
```

## Query planning and execution
The query system determines which stored observations are necessary to answer a request.

### Query planning
1. Identify requested data and spatial and temporal grid.
2. Use bucket lookups and `metadata.jsonl` to locate candidate partitions.
3. Check the actual observation coverage and select suitable hierarchy levels.
4. Identify the remaining observations that require additional acquisition or estimation.

The planner selects the coarsest available products that preserve the information needed by the request.

### Query execution
The executor reads the selected portions of each partition, combines their values and aggregation statistics, and resamples observations when needed.

It then applies the requested function and produces the result.

The query manager handles additional downloads separately.

See [Query management](../polaris/README.md) for approval decisions, coverage reportiong, and query monitoring.

## Storage and download limits
POLARIS uses configurable limits to manage disk usage and download sizes. 

```yaml
access:
  total_storage_bytes: null
  storage_limit_percent: 75
  download_limit_percent: 10
  query_download_limit_percent: 20
  half_life_days: 30
```

| Parameter | Description |
|---|---|
| `total_storage_bytes` | Total storage allocation. `null` uses the capacity of the filesystem containing the managed data |
| `storage_limit_percent` | Maximum share of the allocation used by managed data |
| `download_limit_percent` | Maximum share of remaining allocation available for an ordinary download batch |
| `query_download_limit_percent` | Maximum share of remaining allocation available for an interactive query download |
| `half_life_days` | Rate at which previous queries lose weight in the query monitor |

For example, consider a 100 GB allocation with 50 GB of managed data.

| Limit | Calculation | Result |
|---|---|---:|
| Maximum managed storage | 75% of 100 GB | 75 GB |
| Remaining managed storage allowance | 75 GB − 50 GB | 25 GB |
| Ordinary download allowance | 10% of remaining 50 GB | 5 GB |
| Interactive download allowance | 20% of remaining 50 GB | 10 GB |

## Changing the storage layout

### Change geographic buckets.
Edit `container_grid` in `config.yaml`.
```yaml
container_grid:
  lon_min: 0
  lat_min: -90
  lon_size: 30
  lat_size: 15
```

Longitude size must divide $360^{\circ}$ exactly, and latitude size must divide $180^{\circ}$ exactly. The latitude origin must remain $-90^{\circ}$.

Changing these parameters requires regenerating the bucket lookup for every registered grid.

### Change spatial partitions
Spatial paratition boundaries are determined by `align_tiles()` in `storage/ingest_data/windows.py`.

The partitioning logic aligns tile boundaries with the supported coarseness factors and ensures that each native cell belongs to a single spatial partition.

### Change temporal partitions
Temporal partition boundaries are determined by `partition_periods()` in `storage/hierarchy.py`.

Changing this function affects how new products are grouped into files. Existing files retain their previous layout until they are migrated or rebuilt.
