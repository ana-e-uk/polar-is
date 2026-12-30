# Understanding POLARIS

POLARIS manages the process of acquiring, organizing, and querying environmental data. Its components support two main workflows.
* **Data ingestion** prepares observations from external repositories or local files and organizes them in storage.
* **Data access** answers user queries using stored observations, precomputed aggregates, and additional downloads when necessary.

The web interface and command-line interface share the same query processing and storage system.

## System overview
```text
        Web interface          Command-line interface
               │                         │
               └────────────┬────────────┘
                            │
                         API server
                            │
                     Query management
                            │
                     Query planning
                            │
              ┌─────────────┴─────────────┐
              │                           │
       Available data                Missing data
              │                           │
       Read and resample            User approval
              │                           │
              │                    Remote download
              │                           │
              │                        Ingestion
              │                           │
              │                     Updated storage
              │                           │
              │                     Replan query
              └─────────────┬─────────────┘
                            │
                     Query execution
                            │
                   Visualization or data
```

A query can also return available observations alone or use labelled estimates when the user declines a download.

## Project structure
```text
├── api/
│   ├── command_line/
│   └── interface/
|       └── frontend/
├── polaris/
│   ├── services/
│   └── visualization/
├── storage/
│   ├── data/
│   ├── ingest_data/
│   │   └── get_remote_data/
│   └── query_data/
├── tests/
│   └── benchmarks/
|   └── integration/
└── pyproject.toml

```
## Components

### Command-line interface
`api/command_line/`

The CLI allows users to describe queries, submit them to a POLARIS server, and download PNG plots or NetCDF files. It mainitains named data objects so users can perform multiple operations on the same selection.

[Installation and usage](README.md#command-line-interface)

[CLI sppecifications](api/README.md#command-line-interface)

### Web intreface and API
`api/interface/`

The frontnend providdes interactive controls for selecting datasets, regions, time intervals and query finctions. The baciend accepts requests from both interfaces and provides access to the catalog, query jobs, and results.

[API documentation](api/README.md)

### Storage and ingestion
`storage/`

The storange component organizes observations by dataset, variable, spatial extent, time interval, and resolution. During ingestion, POLARIS standardizes incoming data and precomputes selected spatial and temporal aggregates.

[Storage and ingestion documentation](storage/README.md)

### Query management
`polaris/services/`

The query manager validates requests, schedules, jobs, coordinates access to storage, and prepares results for the requesting interface. [Query management documentation](polaris/README.md)

### On-the-fly resampling
`storage/query_data/`

When the requested resolution is unavailable as a stored product, POLARIS checkes whether it can compute the resolution from existing observations or aggregates. 

For example, a query requesting daily temperatures can use hourly observations if the daily product has not been stored.

[Query planning and resampling](polaris/README.md#on-the-fly-resampling)

### On-the-fly downloads
`polaris/services/acquisition.py`

When a query requires observations that are missing from storage, POLARIS determines which provider requests to use. The user can revoew the proposed download before POLARIS retrieves and ingests the additional data.

[On-the-fly downloads](polaris/README.md#on-the-fly-downloads)

### Query monitor
`polaris/services/query_monitor.py`

POLARIS logs submitted queries with `accepted` indicating admission to the job queue. The monitor considers both accepted and rejected requests it can plan. A search across datasets submits one `local_only` job per matching variant. These count toward retention only.

[Query monitor](polaris/README.md#query-monitor)

## Running POLARIS locally

To connect to an existing server, follow the [CLI installation instructions](README.md#install). 

To maintain your own POLARIS instance, install the server dpendencies and configure a local data store. 

### Requirements

| Requirement | Purpose |
|---|---|
| Python 3.12+ | POLARIS backend, CLI, and storage |
| Git | Downloading the repository |
| Node.js and npm | Building the web interface |
| ESMPy/ESMF | Regridding with xESMF where required |
| Provider credentials | Downloading data from external repositories |
| Disk space | Source data, stored products, and temporary processing files |

### Installation
```bash
git clone https://github.com/ana-e-uk/polar-is.git
cd polar-is

python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test,plot,remote]'
```

The optional dependency groups enable testing, PNG generation, and remote downloads.

### Initialize a local instance

1. Review the storage paths and configureation in `config.yaml`.
2. Prepare the data management policy and source files.
3. [Ingest data](storage/README.md#data-ingestion).
4. [Build and start the web interface](api/README.md#run-the-built-application).
5. Connect through the browser or CLI.

```bash
.venv/bin/polar-is \
  --server http://127.0.0.1:8000 \
  --output ./polar-is-results
```

### Main configuration

POLARIS reads its shared configuration from [config.yaml](config.yaml).

| Parameter | Purpose |
|---|---|
| `name_docs` | Supported repositories, datasets, variables, grids, and dataset parameters |
| `frontend_titles` | Display names and resolution labels |
| `container_grid` | Geographic bucket dimensions and origin |
| `supported_coarseness_factors` | Supported spatial resolutions |
| `supported_query_functions` | Available query functions |
| `function_aggregation_methods` | Available query aggregation methods |
| `combined_dataset` | Configuration for combining compatible datasets |
| `access` | Storage limits, download limits, first-download aggregation defaults, and query monitoring |
| Directory and file paths | Locations of stored data, catalogs, indexes, logs, and temporary files |

Additional configuration is provided through ingestion policies and server environment variables.

## Extending POLARIS

### Add a query function

A query function defines an operation that users can perform on a selected dataset.
1. Define the function's inputs, aggregation behavior, and expected output.
2. Register its name in `supported_query_functions` in `config.yaml`.
3. Implement its planning and execution behavior in `storage/query_data/`.
4. Update result serialization and visualization in `polaris/`.
5. Expose the function through the web interface and CLI.
6. Test its results against a small dataset with known values.

Existing functions such as `timeseries` and `heatmap` provide examples of operations that aggregate along different dimensions.

### Add a repository

A repository identifies an external data provider, such as the Copernicus Climate Data Store.

1. Register the repository and its display name in `config.yaml`. 
2. Define how POLARIS communicates with the provider.
3. Implement and register a download adapter if remote acquisition is supported.
4. Validate downloaded files and their spatial and temporal coverage.

[Detailed guide to adding a repository](storage/documentation/HOW_TO_add-new-repo.md)

### Add a dataset

A dataset describes a collection of observations provided by a repository.

1. Register its spatial grid, temporal sampling, variables, and additional parameters.
2. Define how incoming files are standardized.
3. Add provider-specific request handling if remote downloads are supported.
4. Ingest a small sample and verify its results.

[Detailed guide to adding a dataset](storage/documentation/HOW_TO_add-new-dataset.md)

### Add a variable

Variables may have different names in different repositories. POLARIS maps these names to a common scientific name.

For example, ERA5 uses `t2m` for 2 meter air temperature. 

```yaml
variables:
    t2m: 2m_temperature
```

To add a vairlable, update the following settings.
* `name_docs` -- map the source variable name to its canonical POLARIS name.
* `frontend_titles.variable` -- provide a readable display name.
* `access.aggregation` -- specify the default aggregation for on-demand downloads, when applicable.

Define its aggregation policy during ingestion and verify its units, measurement conditions, and provider compatibility.

### Change buckets or partitions

Buckets determine how geographic searches are narrowed. Partitions determine how observations are divided into physical files.

Bucket dimensions are configurable in `config.yaml`. Spatial partition boundaries are derived from bucket boundaries and supported coarseness factors. Temporal partition boundaries are defined in `storage/hierarchy.py`.

See [Changing the storage layout](storage/README.md#changing-the-storage-layout) before modifying an existing store.

### Testing

Run the Python test suite from the repository root.
```bash
.venv/bin/python -m pytest
```

Build the frontend to check the TypeScript and production build.
```bash
cd api/interface/frontend
npm run build
```

Additional performance measurements and real-data experiements are available in the [benchmarks](tests/benchmarks/storage_benchmark_report.md) and [integration report](tests/integration/REPORT.md).
