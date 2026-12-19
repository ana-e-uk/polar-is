# Add a dataset

1. Register the repository and dataset in `config.yaml` under `name_docs`. Set the
   grid definition, native cadences, physical variant parameters and mapping
   from source field names to canonical scientific variables. Use different
   names or parameters for different measurement heights.
2. For local NetCDF input, follow the [v1 ingestion guide](../README.md).
   Specify the classification and selected pairs for each managed variable.
3. For remote retrieval, add a dataset module next to
   [era5_single_level.py](../ingest_data/get_remote_data/repo_copernicusclimatedatastore/datasets/era5_single_level.py)
   and register it in the provider's `DATASETS` mapping. Its `build_requests`
   yields collection names and provider parameters for inclusive dates. Check
   the native grid, cadence, coordinate conventions and allowed variables.
4. Verify the returned field, grid, time coverage and conversion before queuing
   a download. Include mocked retrieval and incremental equivalence tests.
