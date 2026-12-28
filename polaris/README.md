# POLARIS query management

The `polaris/` component coordinates user queries, access to storage, additional data acquisition, and result generation.

It connects the web and command-line interfaces to the storage system.

## Components
```text
polaris/
├── config.py
├── services/
│   ├── job_service.py
│   ├── query_service.py
│   ├── acquisition.py
│   ├── query_log.py
│   ├── query_monitor.py
│   ├── result_serializer.py
│   └── cleanup.py
└── visualization/
    ├── plot_model.py
    └── png_renderer.py
```

| Component | Responsibility |
|---|---|
| Configuration | Loads shared settings from `config.yaml` |
| Job service | Schedules queries and maintains their status |
| Query service | Validates query cost and coordinates execution |
| Acquisition | Identifies missing observations and prepares download proposals |
| Query log | Records accepted queries |
| Query monitor | Evaluates storage |
| Result serializer | Converts query results into structures used by clients |
| Visualization | Generates plots and PNG files |
| Cleanup | Removes expired query outputs |

### Query lifecycle
A query passes through five main stages.

1. **Validation.** POLARIS checks the requested dataset, variable, region, time interval, function, and resolution.
2. **Planning.** The storage system identifies which stored products can answer the query and determines any remaining gaps.
3. **Data acquisition.** If additional observations are needed, POLARIS prepares a download proposal for the user.
4. **Execution.** POLARIS reads the selected data, performs any necessary resampling, and applies the requested function.
5. **Result generation.** The server prepares the requested visualization or data files.

### Job states
| State | Description |
|---|---|
| `queued` | Waiting for an available worker |
| `running` | Processing the query |
| `awaiting_approval` | Waiting for a user decision about missing data |
| `completed` | Results are available |
| `failed` | An error prevented completion |
| `cancelled` | The job was cancelled |
| `expired` | The job or its results have exceeded their lifetime |

A job awaiting approval releases its worker so other queries can run.

## On-the-fly resampling

POLARIS stores selecet combinations of spatial and temporal resolutions, called hierarchy levels.

Storing every possible combination would require additional storage. Instead, the query planner determines whether the requested resolution can be computed from the products already available. 

Consider an hourly dataset with native spatial resolution of $0.25^{\circ}$.

| Requested resolution | Available resolution | Processing |
|---|---|---|
| Daily, 0.5° | Daily, 0.5° | Read the stored product directly |
| Daily, 0.5° | Hourly, 0.5° | Aggregate observations across time |
| Daily, 0.5° | Daily, 0.25° | Aggregate neighboring spatial cells |
| Daily, 0.5° | Hourly, 0.25° | Aggregate across both time and space |
| Hourly, 0.25° | Daily, 0.5° only | Request missing observations or offer an estimate |

The planner selects products according to the requested operation and coverage. It prefers coarser products whenever they preserve the information required to compute the result correctly.

For example, a heatmap covering a complete month may use stored monthly aggregates. A query requesting individual daily values needs products that preserve those daily values.

### Exact results and estimates

Finer observations can be aggregated to produce coarser results. A coarse aggregate generally cannot recover the original individual observations.

When the necessary detail is missing, POLARIS can offer a labelled estimate based on an available coarser product. The user must explicitly allow these estimates. 

See [Storage hierarchy](../storage/README.md#storage-hierarchy) for information about the values retained at each level.

## On-the-fly downloads
When a query cannot be fully answered from storage, POLARIS determines whether the missing observations can be retrieved from a supported external repository.

```text
Missing observations
        │
        ▼
Identify provider requests
        │
        ▼
Estimate download and storage size
        │
        ▼
Check configured limits
        │
        ▼
Request user decision
        │
        ▼
Download and ingest approved data
        │
        ▼
Replan and execute the query
```

The proposed download may cover a larger area or time interval than the original query because repositories impose their own request boundaries. 

### User decisions
| Decision | Result |
|---|---|
| Download | Retrieve approved observations, ingest them, and run the query again |
| Use available data | Return results from existing storage with coverage warnings |
| Allow estimates | Use available observations and labelled coarser estimates where possible |

Approved downloads become part of the managed data store and can be used in subsequent queries.

If a request exeeds a configured limit, POLARIS lists why the download is unavailable.

## Query results and coverage
A query result contains the requested values, their coordinates, source information, and coverage information.

Coverage describes how much of the requested space and time POLARIS could answer.
* **Hits** represent requested positions covered by available data.
* **Misses** represent positions where the required observations are unavailable.
* **Estimates** identify values derived from coarser products.

For `find-time` and `find-area`, coverage is evaluated before applying the filter. A query may have complete coverage and return no matching values.

### Query log
POLARIS records accepted queries in the following file.

```text
storage/data/query_log.jsonl
```

Each line contains a JSON record describing the query submission.

| Information | Description |
|---|---|
| Job ID | Unique query identifier |
| Submission time | UTC time when the request was accepted |
| Client | Web interface, CLI, or API |
| Owner | Owner label associated with the job |
| Query | Requested data and operation |
| Outputs | Requested result formats |

The query log persists after temporary query results expire. Access tokens, result downloads, and status checks are excluded.

### Query monitor

The query monitor uses previous queries to evaluate how effectively POLARIS uses its storage. It answers three main questions.

* Which stored resolutions are useful for answering queries?
* Which missing observations would benefit previous queries?
* Which products could be removed if storage exeeds its configured limit?

Recent queries are weighted more than older queries. By default, a query submitted 30 days ago receives half the weight of a query submitted today.

### Generate a storage proposal
Run the following command from the repository root.

```bash
.venv/bin/python -m polaris.services.query_monitor \
  propose plan.json
```
The generated proposal includes the following information.

| Field | Description |
|---|---|
| `retain` | Storage levels to keep |
| `remove` | Storage levels proposed for removal |
| `download` | Additional data proposed for acquisition |
| `deferred` | Requests that cannot currently be accommodated |
| `storage_bytes` | Current managed storage |
| `projected_bytes` | Estimated storage after the proposed changes |
| `projected_transfer_bytes` | Estimated download size |
| `executable` | Whether the proposal fits within configured limits |

### Apply a proposal
Review the proposed changes before approving them.

```bash
.venv/bin/python -m polaris.services.query_monitor \
  apply plan.json \
  --approve "REVIEWED_ID"
```

Replace `REVIEWED_ID` with the identifier from the reviewed proposal.

POLARIS checks that the storage contents, query workload, and configuration still match the proposal before applying it.

Applying a proposal can remove stored products and download additional data. Generating a proposal leaves the managed storage unchanged.

### Configuration

The query monitor uses the `access` section of `config.yaml`.

```yaml
access:
  total_storage_bytes: null
  storage_limit_percent: 75
  download_limit_percent: 10
  query_download_limit_percent: 20
  half_life_days: 30
```

See [Storage and download limits](../storage/README.md#storage-and-download-limits) for the meaning of these parameters.

### Temporary results

Generated query outputs are stored under the configured query results directory.
```text
storage/data/tmp/query_results/
```

Results expire after 10 minutes by default. The server performs cleanup during normal operation and at startup.

To preview expired output cleanup, run the following command.
```bash
.venv/bin/python -m polaris.services.cleanup --dry-run
```
