# Offline integration of Polaris ingestion and access

The two supplied 2025 temperature files were opened read-only. Tests used
temporary stores and compressed copies of selected observations. A global day
of ERA5 and three full days of CARRA East exercised the large grids. A separate
8 × 8 ERA5 sample covered all 8,760 hours on a small test grid.

The full Python suite passed **297 tests in 166.71 seconds** with warnings
treated as errors. This includes 18 real-data integration scenarios. Updated
TestClient dependencies removed the deprecations. Empty Dask chunks now use
neutral values during min/max reductions and restore missing results when
the final valid count is zero.

The frontend built without warnings. Modular Plotly reduced the largest
JavaScript chunk from 4,841 kB to 391.47 kB. Two separate Firefox tests
checked both a time series and a heatmap against real ERA5 values. The
interface selected factor 1 for the current-year fixture and factor 2 for
the historical fixture. Both selections matched the query log.
During dependency installation npm flagged Plotly's transitive Mapbox package
as deprecated. The app uses scatter and heatmap traces and excludes Mapbox
from the production bundle.

## Estimated cost for the supplied files

These are **extrapolations** for separate, empty stores. The default
policy retains native factor 1 for the current UTC calendar year. The
benchmark ran in 2026, so both 2025 inputs were historical. All years retain
source timestamps at spatial factor 4, daily products at factor 2, monthly
products at factors 1 and 4, and yearly products at factors 2 and 4.
GB and MB are decimal throughout. The last column includes one original file.

| Input | Observed file size | Estimated time | Estimated managed bytes added | Total with input |
|---|---:|---:|---:|---:|
| ERA5, 721 × 1,440, hourly | 13.26 GB | 59.3 min | 9,695,400,964 | 22.95 GB |
| CARRA East, 989 × 789, three-hourly | 3.45 GB | 16.3 min | 3,365,227,156 | 6.82 GB |

The combined estimate falls from 31.83 GB to 13.06 GB of managed data and
from 97.2 to 75.7 minutes compared with retaining native factor 1 for 2025.
The [estimator](../../storage/README.md#estimate-time-and-storage-before-ingestion)
still charges for reading, standardizing and reducing every observation.
The timing model attributes 0.16 seconds per million observations to input
processing and an additional 0.11 seconds per million native values written.
The earlier split of 0.09 and 0.18 overstated the time saved by omitting
native output. Both models charge the same total when retaining all native data.

ERA5 has 365 complete days and a full year. The CARRA file lacks
2025-10-20 00:00 UTC. Its 2,919 timestamps yield 364 complete days, 11 complete
months and no complete annual product. The seven October 20 observations are
available at factor 4 and as pending native samples for continuation.
The missing day does not contribute a complete daily value.

## Measured effect of changing native retention

Both policies ingested the same January 2025 crop into a fresh store three
times. The control explicitly retained 2025 at native factor 1. The default
kept the other six levels eligible. The order alternated between repetitions.
Times are medians. Managed sizes include all shared geometry and support files.

| Input | Keep native | Current year only | Time saved | Managed MB before → after | Storage saved |
|---|---:|---:|---:|---:|---:|
| ERA5, 7 days, 120 × 240 | 3.161 s | 2.749 s | 13.0% | 21.49 → 13.43 | 37.5% |
| CARRA East, 3 days, 344 × 348 | 2.502 s | 2.178 s | 12.9% | 27.42 → 23.05 | 15.9% |

Grid registration is a large share of the cost for short crops. It happens
once per grid and therefore accounts for a smaller share of a full year.

## Incremental storage measured on ERA5

The initial January 1–4 file occupied 6,810,668 bytes on disk. Its new store
used 11,309,783 bytes, including the shared global grid. Replaying that file
changed no partitions. A January 3–6 file of 6,833,774 bytes extended two
existing partitions with two new days.

| Operation | Before | After | Previewed delta | Published delta |
|---|---:|---:|---:|---:|
| Replay January 1–4 | 11,309,783 | 11,309,783 | 0 | 0 |
| Add January 3–6 | 11,309,783 | 12,730,701 | +1,420,918 | +1,420,918 |

These counts are bytes. A rewrite replaces an existing partition, so only
the difference in size contributes to net growth. The preview ran the source
pipeline in a disposable stage and took 1.27 and 1.92 seconds respectively.
It excludes post-ingestion combination. The fixture used one source.
See [preview instructions](../../storage/README.md#measure-an-incremental-rewrite).

## Measured runs

Each row used a fresh process and a new store. Time covers the ingestion call,
including preflight, standardization, product and index writes, verification and
the automatic combination check. It excludes selecting, loading and recompressing
the subset, estimating and querying. Peak resident memory covers the process
through ingestion, including fixture preparation. The compressed subset sizes
differ from a proportional slice of the original NetCDF.

| Input | Input MB | Seconds measured / estimated | Managed MB measured / estimated | Managed / input | Peak MB |
|---|---:|---:|---:|---:|---:|
| ERA5 Jan, 1 tile × 1 day | 1.65 | 0.91 / 0.82 | 9.18 / 9.20 | 5.55 | 297 |
| ERA5 Jan, 1 tile × 4 days | 6.81 | 1.75 / 1.61 | 11.31 / 11.36 | 1.66 | 480 |
| ERA5 Jan, 1 tile × 12 days | 20.88 | 3.92 / 3.71 | 16.95 / 17.12 | 0.81 | 966 |
| CARRA East Jan, full grid × 1 day | 24.71 | 5.70 / 5.39 | 28.78 / 28.46 | 1.16 | 576 |
| ERA5 Apr, 2 tiles × 7 days | 23.73 | 5.16 / 4.54 | 18.38 / 18.65 | 0.77 | 690 |
| CARRA East Apr, full grid × 3 days | 49.96 | 11.01 / 10.55 | 46.06 / 46.30 | 0.92 | 1161 |
| ERA5 Apr, 1 tile × 30 days | 52.03 | 8.62 / 8.63 | 30.09 / 30.46 | 0.58 | 1867 |
| ERA5 Apr, global × 1 day | 54.31 | 20.58 / 20.82 | 35.92 / 37.90 | 0.66 | 549 |

The January pilots informed the coefficients. The four April runs used
separate dates for validation. Maximum absolute relative errors in those
runs were 12.0% for elapsed time and 5.5% for managed bytes. These are single
observations on one computer. They do not establish an error bound for larger files.

### Checks after the cadence and approval changes

Two fresh offline runs reproduced the measured storage totals. Other tests
were running concurrently, so these times are separate from the calibration
measurements above.

| Input | Seconds measured / estimated | Managed bytes measured / estimated |
|---|---:|---:|
| ERA5 global, April 1 | 21.05 / 20.82 | 35,916,238 / 37,902,760 |
| CARRA East, April 1–3 | 11.65 / 10.55 | 46,055,826 / 46,303,797 |

The ERA5 provider approval, local file and prospective size modes each
estimated 37,902,760 managed bytes. The separate 199,407,616-byte transfer
allowance covers 24,917,760 native observations plus one file header. No
transfer took place. An offline year-long proposal split into 12 monthly
files also matched a single local estimate, including both yearly products.
Reading the original 2025 files with the dataset policies and no grid
override reproduced both full-file estimates above.

### Model assumptions

The model counts actual tile cuts, complete time labels, output files, cells
per level, pending samples and monthly support files. Temperature pilots
suggested about 1.65 compressed bytes per native value, 8–10.5 per derived
cell and 5.4–6.6 per daily support cell, plus fixed file overhead. Time
combines input size, work on padded tiles, compression of stored values
and per-file costs. The coefficients in [estimate.py](../../storage/ingest_data/estimate.py)
target this machine and the current NetCDF settings. Masks, variable entropy,
chunk layout, disk throughput, large catalog updates and concurrent work can
affect both estimates. Treat them as planning numbers for new partitions.
An incremental rewrite can add much less storage. Combined products, regridding,
downloads, query artifacts and peak scratch space are outside this model.

| Measured example | Products | Continuation | Grid and buckets | Indexes and catalogs |
|---|---:|---:|---:|---:|
| ERA5 global day | 20,206,663 | 7,204,100 | 8,378,342 | 127,133 |
| CARRA East three days | 15,005,827 | 12,260,791 | 18,759,845 | 29,363 |

All columns are logical file bytes. A grid is shared across variables. The first
small ERA5 crop pays for the entire grid, explaining the high initial ratio.
[measurements.json](measurements.json) contains exact totals and per-level sizes.

## Query checks and measurements

The reference compares results to the raw arrays using independent NumPy
reductions, latitude-band weights for the regular grid and equal projected
cell weights. It checks timestamps, coordinates, filtered results, valid
sample counts through the reductions, masks, spatial coverage, mixed reducers
and both native and coarser choices.

The table shows a 30-day, 8 × 8 ERA5 request on the 120 × 240 April tile,
plus a one-day hourly request and one day of CARRA East. Times are single runs.
Execution includes writing the result NetCDF. Read bytes count decoded selections
from the executor's field slices. They exclude planning, coordinates, filesystem
caching and any extra work decompressing underlying HDF5 chunks.

| Request | Planned level / factor | Plan ms | Execute ms | Field slices | Decoded bytes | Output slots |
|---|---|---:|---:|---:|---:|---:|
| Daily get-data | Day / 1 | 111.5 | 83.2 | 2 | 23,040 | 1,920 |
| Daily timeseries | Source / 4 | 31.0 | 81.0 | 2 | 46,080 | 30 |
| Daily heatmap | Month / 1 | 27.6 | 36.3 | 2 | 460,800 | 64 |
| Daily find-time above 500 K | Source / 4 | 30.2 | 85.4 | 2 | 46,080 | 0 |
| Daily find-area above 500 K | Month / 1 | 28.0 | 34.5 | 2 | 460,800 | 0 |
| Hourly get-data, factor 1 | None | 62.4 | 0.1 | 0 | 0 | 0 |
| Hourly get-data, factor 4 | Source / 4 | 12.3 | 59.0 | 2 | 1,536 | 96 |
| CARRA source, factor 1 | None | 88.9 | 0.1 | 0 | 0 | 0 |
| CARRA source, factor 4 | Source / 4 | 75.6 | 60.7 | 2 | 512 | 32 |

The daily get-data request used factor-1 daily continuation statistics.
The time series used factor-4 spatial products. The heatmap used a single
complete monthly product. Its two fields fit the small-field read threshold
and were read in full. Separate median-threshold tests verified nonempty
filtered results. Exact historical requests for native factor 1 returned
no local results for these complete days. Both factor-4 requests used
one partition each. No download was attempted by the benchmark.
The projected output contains a rectangular array with masked positions
outside the geographic selection.

The separate NetCDF benchmark checked all four read strategies on nine
size and selection combinations. On a 32 MiB field, median automatic read
times were 51.02 ms for sparse points, 12.44 ms for a compact selection and
142.44 ms for a dense one. Each strategy returned the expected values.

## Coverage and limitations

- Fresh storage, separate management records, incremental versus one batch,
  overlap, retry from a standardized checkpoint, identical replay, same-level
  replacement, partial estimates, coverage promotion, fixed bucket boundaries,
  month boundaries and complete-year rollups ran against extracted observations.
- The one-hour ERA5 correction found a real defect. An auxiliary singleton
  `expver` coordinate removed the only timestamp. Standardization now preserves
  canonical axes while retaining provider provenance.
- Optional local ERA5 sea-surface temperature supplied acquired NaNs on leap
  day. CERRA daily precipitation supplied a leap-month accumulation check.
  CERRA is a distinct supplemental file. The projected fixtures use local
  dataset definitions, including a 2 m CARRA identity separate from the
  configured remote height levels.
- Two controlled identities on the same small ERA5 grid used consecutive
  days aligned to a common test date. This checks automatic combination,
  replay, source isolation, Combined-first selection and local fallback.
  It does not validate scientific agreement between ERA5 and CARRA.
- A local replacement for the CDS client served real slices through the
  normal request flow. Tests exercised decline, estimation, approval, reuse
  after interruption, missing-day and missing-edge requests, retention
  updates, logging, monitor limits, administrator approval and queries
  after removal and reacquisition.
- Tests fixed the UTC year to 2025 for scenarios requiring native products
  and to 2026 for historical cases. A historical hourly time series used the
  existing factor-4 data for an 8 × 8 region. A 2 × 2 corner required approval
  for native data and reused it on repeat. Rollover tests verified that saved
  policies advance while existing native values can still receive corrections.
  For a query crossing New Year, the proposal added both requested historical
  years to retention and requested only the missing December 31. An hourly
  factor-4 request reused the source factor-4 policy without adding a duplicate
  product or extending factor-1 retention.
- The CLI used the FastAPI test transport. Headless Firefox used a loopback
  server and the built interface. Tests checked catalog and availability,
  Plotly values, PNG, NetCDF and result expiration. Map tiles were blocked.
- Live remote transfers and real cross-grid xESMF remain separate tests.
  No full-year, full-domain ingestion or peak scratch-space measurement
  was attempted.

## Reproduce

Run from the repository root. The tests read files only when
`POLARIS_REAL_DATA` is set. The two temperature filenames are required.
The SST and precipitation tests skip when those supplementary files are
absent. See [local_data.py](local_data.py) for file names.

```bash
export POLARIS_REAL_DATA="$HOME/Downloads"
.venv/bin/python -m pytest -q tests/integration tests/test_estimate.py
.venv/bin/python -m pytest -q -W error
.venv/bin/python -m tests.integration.benchmark > /tmp/polaris-measurements.json
.venv/bin/python tests/benchmarks/benchmark_netcdf_reads.py
npm run build --prefix api/interface/frontend
.venv/bin/python -m pytest -q tests/integration/browser_smoke.py
```

The browser test requires a local Firefox executable (`FIREFOX` can override
its path), loopback binding and the built frontend. It uses a temporary
profile and store. The benchmark uses macOS or Linux process memory counters.
The reported run used macOS arm64, Python 3.14.7, NumPy 2.5.3, xarray 2026.7.0,
pandas 3.0.6 and h5netcdf 1.8.1.
