# Add a repository

## Register a provider for local files

1. Check `name_docs` in [config.yaml](../../config.yaml) for an existing
   identifier. Reuse it even if its dataset mapping is empty. For example,
   NASA Earthdata uses `nasaearthdata`.
2. Add a new repository key there if needed and put its display label in
   `frontend_titles.repository`. Use the same stable key in policies, manifests
   and queries. Changing it later changes dataset identities.
3. [Register each dataset](HOW_TO_add-new-dataset.md), including its
   canonical variable names, physical parameters, resolution labels and
   aggregation defaults. Use unique dataset keys because the aggregation
   defaults are keyed by dataset.
4. Restart the process and ingest a small sample in a separate data root.
   Verify the repository, dataset, variable, native grid and timestamps in the
   resulting catalog and a query. Registration alone creates no observations.

For example, the following excerpt registers just the `THV` field from
MERRA-2. Merge these entries with the existing sections.

```yaml
name_docs:
  nasaearthdata:
    merra2_m2i1nxint:
      display_name: MERRA-2 M2I1NXINT
      grid: {type: rectilinear, name: regular, resolution: ["0.5 x 0.625"], units: degrees}
      variables: {THV: vertically_integrated_virtual_potential_temperature}
      additional_parameters: {}
      temporal_sampling: ["1H"]
frontend_titles:
  repository: {nasaearthdata: NASA Earthdata}
access:
  aggregation:
    merra2_m2i1nxint:
      average: [vertically_integrated_virtual_potential_temperature]
```

The corresponding local manifest line uses the source field name and
the same latitude × longitude resolution string.

```json
{"repository":"nasaearthdata","dataset":"merra2_m2i1nxint","variable":"THV","spatial_resolution":"0.5 x 0.625","temporal_resolution":"1H","additional_parameters":{},"file_paths":["/absolute/path/MERRA2_400.inst1_2d_int_Nx.20150101.nc4"]}
```

Follow the [dataset guide](HOW_TO_add-new-dataset.md#4-pair-a-local-manifest-with-a-management-policy)
to supply the matching management policy. Local files require no provider
credentials or downloader. The MERRA-2 registration supports local NetCDF input.

## Optional remote downloads

1. Create a module under `storage/ingest_data/get_remote_data/` and register
   it in [EXECUTORS](../ingest_data/get_remote_data/get_remote_data.py)
   under the same repository key. Import optional provider dependencies
   lazily and keep credentials outside Git.
2. Implement `build_requests(record, variable, start, end, settings)` to
   yield collection names and provider parameters for inclusive dates.
   Implement `run(request, path, settings, client=None)` to write NetCDF to
   the supplied temporary path and return its size in bytes.
3. Extend the downloader's planning, grid estimation and verification for the
   provider. Check the requested field, units, native spacing, time coverage
   and offsets for subsets before the shared downloader queues the file.
4. Use a fake client to test success, unsupported requests, incomplete
   coverage, retries and incremental updates. See the [ingestion guide](../README.md).
