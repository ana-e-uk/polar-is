# Polar-is APIs

The current interface uses FastAPI for HTTP requests and a Vite-built React/TypeScript application for the browser. FastAPI serves the production frontend from `frontend/dist` so the application has one origin.

## Install

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test,plot]'
```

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
before filtering. See the [storage guide](../storage/README.md#query-access)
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