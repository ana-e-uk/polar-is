# POLARIS query management

The `polaris/` component coordinates user queries, access to storage, additional data acquisition, and result generation.

It connects the web and command-line interfaces to the storage system.

## Components

| Component | Responsibility | File |
|---|---|---|
| Configuration | Loads shared settings from `config.yaml` | `config.py` |
| Job service | Schedules and maintains queries | `job_service.py` |
| Query service | Validates query cost and arranges execution | `query_service.py` |
| Acquisition | Identifies missing observations, makes download proposals | `acquisition.py` |
| Query log | Records queries | `query_log.py` |
| Query monitor | Evaluates storage | `query_monitor.py` |
| Result serializer | Prepares query results for clients | `result_serializer.py` |
| Visualization | Generates plots and PNG files | `visualization/` |
| Cleanup | Removes expired query outputs | `cleanup.py` |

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
Identify provider requests
        │
Estimate download and storage size
        │
Check configured limits
        │
Request user decision
        │
Download and ingest approved data
        │
Replan and execute the query
```

The proposed download may cover a larger area or time interval than the original query because repositories impose their own request requirements. 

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

### Query monitor

The query monitor uses previous queries to evaluate how effectively POLARIS uses its storage. It tracks which stored resolutions are most used, missing observations, and unused products based on all queries.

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

Applying a proposal can remove stored products and download additional data. Generating a proposal leaves the managed storage unchanged.

### Temporary results

Generated query outputs are stored under the configured query results directory.
```text
storage/data/tmp/query_results/
```

Results expire after 10 minutes by default. The server performs cleanup during normal operation and at startup.
