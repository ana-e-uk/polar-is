# POLARIS interfaces

POLARIS provides two ways to access the same data and query processing system.

* The **web interface** supports interactive exploration and visualization.
* The **command-line interface** supports interactive queries and local file downloads.

Both interfaces communicate with a FastAPI server through HTTP requests.

## Architecture
```text
api/
├── command_line/
│   ├── cli.py
│   ├── client.py
│   └── data_object.py
└── interface/
    ├── app.py
    └── frontend/
        └── src/
```

| Component | Responsibility |
|---|---|
| `command_line/` | Parses CLI commands and communicates with the server |
| `interface/frontend/` | Displays the interactive data explorer and query results |
| `interface/app.py` | Provides HTTP endpoints and connects requests to the query manager |

## Command-line interface

### Installation

Install the CLI with Python 3.12 or newer.
```bash
git clone https://github.com/ana-e-uk/polar-is.git
cd polar-is
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

### Connection parameters
```bash
.venv/bin/polar-is \
  --server https://iharpv.cs.umn.edu \
  --output ./polar-is-results
```

| Parameter | Description | Default |
|---|---|---|
| `--server` | POLARIS server address | UMN server, unless `POLARIS_API_URL` is set |
| `--output` | Directory for downloaded files | Current directory |

### Data objects

A data object describes a selection of environmental data. It contains the dataset, variable, geographic region, time interval, resolution, and aggregation method.

Creating a data object saves the selection for the current session. A query is submitted when the object is used in a `plot` or `download` command.

```text
data_object NAME REPOSITORY DATASET VARIABLE START END TIME_UNIT SOUTH NORTH WEST EAST COARSENESS AGGREGATION [KEY=VALUE ...]
```

| Argument | Description | Example |
|---|---|---|
| `NAME` | Name assigned to the object | `temp` |
| `REPOSITORY` | Repository identifier | `copernicusclimatedatastore` |
| `DATASET` | Dataset identifier | `era5_single_level` |
| `VARIABLE` | Canonical variable name | `2m_temperature` |
| `START` | Beginning of the time interval | `2025-01-01` |
| `END` | End of the time interval | `2025-01-31` |
| `TIME_UNIT` | Requested temporal resolution | `Day` |
| `SOUTH NORTH` | Latitude bounds | `65 70` |
| `WEST EAST` | Longitude bounds | `-50 -40` |
| `COARSENESS` | Spatial coarseness factor | `2` |
| `AGGREGATION` | Query aggregation method | `mean` |
| `KEY=VALUE` | Dataset-specific parameters | `height=15m region=east` |

**Coordinates must be supplied in the order south, north, west, east.**

Supported time formats are `YYYY-MM`, `YYYY-MM-DD`, and `YYYY-MM-DDTHH` using UTC.

### Examples

Create an ERA5 temperature data object.
```text
data_object temp copernicusclimatedatastore era5_single_level 2m_temperature 2025-01-01 2025-01-31 Day 65 70 -50 -40 2 mean
```

Create a CARRA temperature data object with additional parameters.
```text
data_object carra copernicusclimatedatastore carra_height temperature 2025-01-01 2025-01-07 Day 70 72 10 15 2 mean height=15m region=east
```

Generate plots.
```text
plot temp timeseries
plot temp heatmap
plot temp find-time gt 273.15
plot temp find-area le 260
```

Download the selected data as NetCDF.
```text
download temp
```

**Filter predicates**
| Predicate | Meaning |
|---|---|
| `gt` | Greater than |
| `ge` | Greater than or equal to |
| `lt` | Less than |
| `le` | Less than or equal to |
| `eq` | Equal to |
| `ne` | Different from |

Enter threshold values in the units of the selected variable.

### Commands
| Command | Description |
|---|---|
| `catalog` | List supported repositories, datasets, and variables |
| `status` | Display server access mode and query queue |
| `data_object ...` | Create or replace a data object |
| `objects` | List data objects in the current session |
| `show NAME` | Inspect a data object |
| `plot NAME FUNCTION` | Generate and download a PNG plot |
| `download NAME` | Download data as NetCDF |
| `output [PATH]` | Display or change the download directory |
| `login` | Enter a server access token |
| `logout` | Forget the current token |
| `help` | Display command help |
| `quit` | Exit the CLI |

Data objects are discarded when the CLI exits. Downloaded files remain on your computer.

### Troubleshooting

`401 A valid Polar-is access token is required`
: The server is in token mode. Run `login` and enter a token issued by its
  administrator.

`429 Polar-is is busy; try again shortly`
: The queue is full. Wait briefly and submit the job again.

`422` response
: The server rejected a field or the query exceeded a configured limit. 
  Check `catalog`, coordinate order, time unit, and coarseness.

`Job failed: PNG output requires the optional plotting dependencies`
: The server administrator must install `.[plot]` and restart the server.

`Refusing to overwrite`
: Change the output directory or move the existing downloaded file.

## Web interface

The web interface is a React and TypeScript application built with Vite.

Its main components are localted in `api/interface/frontend/src/`.

| Component | Purpose |
|---|---|
| `App.tsx` | Coordinates the interface and query results |
| `QueryControls.tsx` | Collects query parameters |
| `RegionPicker.tsx` | Allows geographic selection on the map |
| `AvailabilityTable.tsx` | Displays stored data coverage |
| `PlotPanel.tsx` | Displays and compares visualizations |
| `api.ts` | Communicates with the backend |

The frontend obtains supported datasets and query options from the backend. This allows the interface to reflect the server's configuration.

### Frontend and backend communication

Queries run as asynchronous jobs. The frontend or CLI submits a request, receives a job identifier, and checks the job's status until the result is available.
```text
Client                         Server
  │                               │
  ├── Submit query ──────────────►│
  │◄── Job ID ────────────────────┤
  │                               │
  ├── Check status ──────────────►│
  │◄── Queued / Running ──────────┤
  │                               │
  │◄── Download proposal ─────────┤  If required
  ├── Submit decision ───────────►│
  │                               │
  ├── Check status ──────────────►│
  │◄── Completed ─────────────────┤
  │                               │
  ├── Request output ────────────►│
  │◄── Plot or data file ─────────┤
```

### Main API endpoints
| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/catalog` | Retrieve supported datasets and query options |
| GET | `/api/availability` | Retrieve indexed data coverage |
| GET | `/api/v1/status` | Check server and queue status |
| POST | `/api/v1/jobs` | Submit a query |
| GET | `/api/v1/jobs/{job_id}` | Check query status and results |
| POST | `/api/v1/jobs/{job_id}/decision` | Respond to a download proposal |
| DELETE | `/api/v1/jobs/{job_id}` | Request cancellation |
| GET | `/api/v1/jobs/{job_id}/outputs/{group_id}/{kind}` | Download an output file |

### Example query request
```json
{
  "query": {
    "repository": "copernicusclimatedatastore",
    "dataset": "era5_single_level",
    "variable": "2m_temperature",
    "additional_parameters": {},
    "region": {
      "south": 65,
      "north": 70,
      "west": -50,
      "east": -40
    },
    "time_start": "2025-01-01",
    "time_end": "2025-01-31",
    "time_unit": "Day",
    "coarseness_factor": 2,
    "function": "timeseries",
    "aggregation_method": "mean"
  },
  "outputs": ["plot-json", "netcdf"]
}
```

### Output formats
| Format | Purpose |
|---|---|
| `plot-json` | Structured results used by the interactive frontend |
| `png` | Static plots generated by the server |
| `netcdf` | Scientific data files containing values, coordinates, and metadata |

PNG output is available for the four visualization functions. Use `get-data` with NetCDF to retrieve the selected spatiotemporal data.

## Run locally

### Start the backend
From the repository root, install the dependencies and start FastAPI.
```bash
.venv/bin/python -m pip install -e '.[test,plot,remote]'

POLARIS_ACCESS_MODE=anonymous \
.venv/bin/uvicorn api.interface.app:app \
  --host 127.0.0.1 \
  --port 8000 \
  --reload
```

### Start the frontend
In a second terminal, run the following commands.
```bash
cd api/interface/frontend
npm ci
npm run dev
```

Open the address displayed by Vite, typically http://localhost5173.

During development, Vite forwards `/api` requests to FastAPI on port 8000.

### Run the built application
Build the frontend and start FastAPI.
```bash
cd api/interface/frontend
npm ci
npm run build
cd ../../..

POLARIS_ACCESS_MODE=anonymous \
.venv/bin/uvicorn api.interface.app:app \
  --host 127.0.0.1 \
  --port 8000 \
  --workers 1
```

Open http://127.0.0.1:8000.

FastAPI serves the built frontend and API from the same address.

### Server configuration
The server requires an explicit access mode.
| Mode | Behavior |
|---|---|
| `anonymous` | Users share an anonymous identity and a global job queue |
| `token` | Requests require a bearer token associated with an owner |

Token mode requires a `POLARIS_API_TOKENS` mapping. The CLI supports entering an access token through `login`. The current browser client is configured for anonymous requests.

| Environment variable | Default | Description |
|---|---:|---|
| `POLARIS_JOB_WORKERS` | 2 | Concurrent query workers |
| `POLARIS_MAX_ACTIVE_JOBS` | 20 | Maximum active jobs |
| `POLARIS_MAX_QUEUED_PER_USER` | 3 | Additional jobs allowed per token owner |
| `POLARIS_RESULT_TTL_SECONDS` | 600 | Result and approval lifetime in seconds |
| `POLARIS_MAX_PLANNING_CELLS` | 2,000,000 | Maximum planning size |
| `POLARIS_MAX_INPUT_VALUES` | 100,000,000 | Maximum stored input values |
| `POLARIS_MAX_SPATIAL_CELLS` | 250,000 | Maximum spatial cells |
| `POLARIS_MAX_MATCHING_BLOCKS` | 1,000 | Maximum matching storage blocks |
| `POLARIS_MAX_RESULT_VALUES` | 2,000,000 | Maximum returned values |
| `POLARIS_MAX_RESULT_GROUPS` | 5 | Maximum result groups |
| `POLARIS_MAX_OUTPUT_BYTES` | 268,435,456 | Maximum generated output size |

Run a single Uvicorn process using `--workers 1`. The query queue and job registry are maintained in memory within that process. Use `POLARIS_JOB_WORKERS` to configure concurrent query execution.


## Run the built application

Build the browser application once before starting the public server:

```bash
cd api/interface/frontend
npm install
npm run build
cd ../../..
```

For anonymous access on the university host, start FastAPI from the repository root:

```bash
export POLARIS_ACCESS_MODE=anonymous
unset POLARIS_API_TOKENS
export POLARIS_JOB_WORKERS=2
export POLARIS_MAX_ACTIVE_JOBS=10
export POLARIS_MAX_QUEUED_PER_USER=100
export POLARIS_RESULT_TTL_SECONDS=600
export POLARIS_MAX_PLANNING_CELLS=1000000
export POLARIS_MAX_INPUT_VALUES=20000000
export POLARIS_MAX_SPATIAL_CELLS=25000
export POLARIS_MAX_MATCHING_BLOCKS=100
export POLARIS_MAX_RESULT_VALUES=500000
export POLARIS_MAX_RESULT_GROUPS=5
export POLARIS_MAX_OUTPUT_BYTES=52428800

nohup .venv/bin/uvicorn api.interface.app:app \
  --host 0.0.0.0 \
  --port 8001 \
  --workers 1 \
  > ../output.txt 2>&1 &
```

Notes:
* `POLARIS_JOB_WORKERS` defines the number of queries that can run concurrently inside the shared job queue.

* Uvicorn `--workers < int >` sets the number of Uvicorn processes that have an independent in-memory queue and job registry. Current implementation only supports `--workers 1`.

* If the HTTPS proxy runs on the same computer, prefer `--host 127.0.0.1`; otherwise use the address
and firewall policy supplied by the administrator. 

* The per-user limits settings are ignored in anonymous mode; lower it to the desired individual limit for token mode.

* The HTTPS reverse proxy can serve both clients from one origin:

```text
Browser: https://iharpv.cs.umn.edu/
CLI:     https://iharpv.cs.umn.edu/api/v1/jobs
```

* The official reverse proxy should apply IP-based rate limiting and forward the public HTTPS origin to port 8001. 

* PolarIS enforces the shared job capacity and returns HTTP 429 with `Retry-After` when it is busy.

* To end the current application session (started with Uvicorn using `nohum ... &` command):
  * Find its PID
  ```bash
  lsof -nP -iTCP:8001 -sTCP:LISTEN
  ```

  * Stop that PID
  ```bash
  kill <PID>
  ```

  * Verify it stopped
  ```bash
  lsof -nP -iTCP:8001 -sTCP:LISTEN
  ```

* To end the application started in the foreground: `CTRL + C`


## Local development

For local development, run:

```bash
POLARIS_ACCESS_MODE=anonymous .venv/bin/uvicorn api.interface.app:app --reload
```

Then open <http://127.0.0.1:8000>.

The asynchronous queue lives inside this process. Run one Uvicorn worker; multiple independent workers would have separate in-memory queues.

## Job API

Both the web interface and CLI submit jobs to `POST /api/v1/jobs`, then poll
`GET /api/v1/jobs/{job_id}`. Query metadata is kept in memory and generated artifacts expire after ten minutes by default.

Every accepted query is also appended to `storage/data/query_log.jsonl`. Each
JSON Lines record contains the job ID, UTC submission time, client origin,
owner label, requested outputs, and validated query. Rejected requests, access
tokens, polling requests, and output downloads are not logged. The file is not
removed by result cleanup and should be included in the server's normal backup
and log-rotation policy.

Optional tuning variables are:

```text
POLARIS_JOB_WORKERS             default 2
POLARIS_MAX_QUEUED_PER_USER     default 3
POLARIS_MAX_ACTIVE_JOBS         default 20
POLARIS_RESULT_TTL_SECONDS      default 600
POLARIS_MAX_PLANNING_CELLS      default 2000000
POLARIS_MAX_INPUT_VALUES        default 100000000
POLARIS_MAX_SPATIAL_CELLS       default 250000
POLARIS_MAX_MATCHING_BLOCKS     default 1000
POLARIS_MAX_RESULT_VALUES       default 2000000
POLARIS_MAX_RESULT_GROUPS       default 5
POLARIS_MAX_OUTPUT_BYTES        default 268435456
```

Before queueing, Polaris bounds the requested grid and number of space-time
positions, then refines the plan using the index and coverage masks.
When data are missing it estimates local reads and provider transfers separately.
A download over budget leaves local and estimated results available. Input and
output limits apply to the chosen plan. After acquisition Polaris plans again.

### Handling unavailable data

A job can enter `awaiting_approval` and release its worker. Display the
proposal message and review lines, the estimated transfer and storage bytes
and any `unavailable_reason`. The provider may require a full UTC day, a
bounding rectangle, or a whole domain. The full provider parameters are in
`proposal.requests`. For supported downloads, `proposal.limits` reports
total capacity, current managed bytes, the storage cap and the allowance
for this batch. See [how limits are calculated](../storage/README.md#storage-and-download-limits).
Submit the choice to
`POST /api/v1/jobs/{job_id}/decision` and continue polling the same job.

```json
{"proposal_id": "<proposal.id>", "decision": "download"}
```

- `download` checks the scope and limits again, queues the listed provider
  requests, runs ingestion and combination, then replans once. A changed
  proposal requires a fresh query. Disable download if the records list is
  empty or `unavailable_reason` is set. Other choices remain available.
- `decline` returns available values and coverage warnings. With no data the
  result has an empty groups list.
- `estimate` also allows labelled estimates for uncovered positions using a
  parent product where available. It never downloads data.

The job owner can cancel a pending job with `DELETE /api/v1/jobs/{job_id}`.
An approval expires with the configured result TTL. Resuming a job does
not create another query log entry. In anonymous mode all users share one
identity. Use token mode where separate ownership is required.

Find queries include only passing values and their coordinates, with no
Boolean mask. A successful empty selection returns empty arrays. Inspect
`coverage.spatial_percent`, `coverage.estimated`, hit and miss counts, and
warnings for availability. Coverage counts refer to the requested grid
before filtering. See the [storage guide](../storage/README.md#query-planning-and-execution)
for aggregation, fallback and monitor policies.

`GET /api/v1/status` is public and reports the access mode, running jobs,
queued jobs, and shared queue capacity.

## Access modes

**Anonymous mode**

Set the access mode explicitly. Anonymous mode accepts browser and CLI jobs without credentials:

```bash
export POLARIS_ACCESS_MODE=anonymous
```

PolarIS refuses to start if `POLARIS_ACCESS_MODE` is missing or unsupported, so omitting a token configuration cannot accidentally select public access.

In anonymous mode, the global active-job limit is enforced and the per-owner limit is skipped because all participants share an anonymous identity.

**Token mode**

Token mode can be enabled with a token-to-owner mapping:

```bash
export POLARIS_ACCESS_MODE=token
export POLARIS_API_TOKENS='{"replace-with-a-random-token":"researcher-name"}'
```

The server refuses to start in token mode when the token mapping is absent,
empty, or invalid. This is an auditable prototype boundary, not a self-service
identity system.

## Expired-output cleanup

The server removes known expired jobs during normal API use and removes stale
output from previous runs at startup. For cleanup independent of API traffic,
run this command periodically (for example, every five minutes from cron):

```bash
cd /path/to/polar-is
.venv/bin/python -m polaris.services.cleanup
```

Example crontab entry (replace both paths with absolute paths on the server):

```cron
*/5 * * * * cd /path/to/polar-is && /path/to/polar-is/.venv/bin/python -m polaris.services.cleanup >> /path/to/polar-is-cleanup.log 2>&1
```

The command skips jobs with a fresh `.active` marker. A marker older than one
day is treated as residue from a crashed process. Preview cleanup without
deleting anything with:

```bash
.venv/bin/python -m polaris.services.cleanup --dry-run
```

## Develop the frontend

Run FastAPI on port 8000, then start Vite in a second terminal:

```bash
cd api/interface/frontend
npm run dev
```

Vite proxies `/api` requests to FastAPI. Rebuild the frontend before testing
the single-origin production form.

## Test

```bash
.venv/bin/python -m pytest
cd api/interface/frontend
npm run build
```