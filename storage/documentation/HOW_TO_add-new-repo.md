# Add a repository

1. Add the repository key and its datasets to `name_docs` in `config.yaml`.
2. Create a module under `storage/ingest_data/get_remote_data/` and register
   it in [EXECUTORS](../ingest_data/get_remote_data/get_remote_data.py) using
   the same key. Keep optional provider dependencies lazy.
3. Implement `build_requests(record, variable, start, end, settings)` to yield
   provider collection names and parameters for the requested calendar range.
   Implement `run(request, path, settings, client=None)` to produce a local
   NetCDF file at the supplied temporary path. Credentials belong outside Git.
4. Add provider-specific coverage validation to the verification step. Preserve
   canonical grid offsets for subset requests and let the shared downloader
   append verified records to the manifest.
5. Test successful retrieval, unsupported requests, partial failures and retries
   with a fake provider. See [the ingestion guide](../README.md).
