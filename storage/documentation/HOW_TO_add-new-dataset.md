# Add a dataset

## 1. Inspect a representative NetCDF file

Run `ncdump -h /path/to/file.nc` or inspect the file with xarray. Check the source field names, units, time spacing, grid coordinates, projection and vertical coordinate labels. Check the actual dates as well as the filename. Use the provider's native spacing even when a file covers only part of a year.

## 2. Register the dataset

In [config.yaml](../../config.yaml), add a stable dataset key under `name_docs.<repository>`. [Register the repository](HOW_TO_add-new-repo.md) first if it is missing. For example, this entry belongs under `copernicusclimatedatastore`.

```yaml
carra_pressure_level:
  display_name: CARRA Pressure Levels (hPa)
  grid: {type: projected, name: lambert-conformal, resolution: [2.5], units: km}
  variables: {ccl: cloud_cover, z: geopotential, t: temperature}
  additional_parameters: {region: [east], pressure_level: [70, 50, 30, 20, 10]}
  temporal_sampling: ["3H"]
```

- Map the exact, case-sensitive NetCDF keys to canonical names. Queries use the canonical names. Include only fields that should be available.
- Use `additional_parameters` for physical variants such as region, height and pressure. Use `{}` for a dataset without variants.
- Give regular grids their angular spacing in degrees. For unequal spacing, use a string in latitude × longitude order, e.g. `"0.5 x 0.625"`. Regional grids spanning Greenwich can set `longitude_origin: -180` to keep adjacent columns together. Global grids default to a 0° origin.
- Under `access.aggregation.<dataset>`, group canonical names by `average` or `accumulated`. Set matching policies for local ingestion. Add missing labels under `frontend_titles.variable` and the source, 2× and 4× spacings under `frontend_titles.resolution`. Restart running processes to reload settings.

## 3. Check standardization and grid handling

[Standardization](../ingest_data/standardize.py) selects one field and produces a timestamp × y × x array. For pressure data, supply a numeric `pressure_level` in hPa. The reader checks the coordinate units and selects the exact label, converting hPa to Pa when needed. A missing or ambiguous level fails validation. Each level keeps its own catalog identity.

Absolute temperatures in recognized Celsius units are converted after NetCDF decoding and before aggregation. The stored unit is `K`. Missing observations remain missing. Kelvin values are unchanged. For a new physical quantity, check the canonical name and CF `standard_name` before extending the unit logic. Test packed values and a missing value.

For a new grid, check [grid topology](../grid_topology.py) and [`resolve_grid`](../ingest_data/incremental.py). A crop needs the full grid template and offsets if the native domain cannot be reconstructed. Keep the [estimator](../ingest_data/estimate.py) consistent with ingestion.

## 4. Pair a local manifest with a management policy

Write one JSON object per line in `local.jsonl`. This example selects temperature at 70 hPa.

```json
{"repository":"copernicusclimatedatastore","dataset":"carra_pressure_level","variable":"t","spatial_resolution":2.5,"temporal_resolution":"3H","additional_parameters":{"region":"east","pressure_level":70},"file_paths":["/absolute/path/carra.nc"]}
```

In `data_to_manage.json`, use the same selectors, omit `file_paths` and add the aggregation policy and desired storage levels.

```json
{"repository":"copernicusclimatedatastore","dataset":"carra_pressure_level","variable":"t","spatial_resolution":2.5,"temporal_resolution":"3H","additional_parameters":{"region":"east","pressure_level":70},"aggregation":"average","levels":[{"space":"source","time":"source"}]}
```

To cover the entire CARRA file, repeat both records for each combination of `ccl`, `z` and `t` with 70, 50, 30, 20 and 10 hPa. All 15 manifest lines can point to the same local file. Put the 15 policies in one JSON array. The explicit source level above keeps native observations for every year. The default policy limits full-resolution native data to the current UTC month and the preceding 12 months.

## 5. Ingest and verify

From the project root, use a fresh store for a trial run. Set the same environment variable before starting the local API server. Point the CLI at that server with `--server http://127.0.0.1:8000` if using port 8000. Omit the export to use the configured store.

```bash
export POLARIS_DATA_ROOT="$PWD/trial/data"
.venv/bin/python -m storage.ingest_data.ingest_data \
  --downloaded-manifest local.jsonl --data-to-manage data_to_manage.json
.venv/bin/python -m pytest -q tests/test_local_datasets.py tests/test_query.py
```

Check the `datasets`, `variables` and `partitions` tables in `catalog.sqlite` for the expected fields and coverage. Compare a small query with the original file at the same time, grid cell and pressure. See the [ingestion guide](../README.md) for estimates, retention and resuming a checkpoint.

For optional remote retrieval, add a dataset module alongside [era5_single_level.py](../ingest_data/get_remote_data/repo_copernicusclimatedatastore/datasets/era5_single_level.py) and register it in the provider's `DATASETS` mapping. Verify the variable, grid and dates with mocked retrieval and incremental ingestion tests.
