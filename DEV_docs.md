# Overview

## Main directories

```text
├── api/
│   ├── command_line/
│   └── interface/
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

```

**`api/`** see [docs](api/README.md)

**`polaris/`** API job manager

**`storage/`** see [docs](storage/README.md)

**`tests/`** code tests, benchmarks


## Start official web interface

```bash
nohup .venv/bin/uvicorn api.interface.app:app \
  --host 0.0.0.0 \
  --port 8001 \
  --workers 1 \
  > ../output.txt 2>&1 &
```

## Project requirements

**Software**

- Python >=3.12
- Node.js 20.19+ or 22.12+
- npm
- Git
- Python dependencies from `pyproject.toml`
- ESMPy/ESMF for xESMF regridding
- Reverse proxy (e.g. Apache)
- Service manager like systemd
- TLS certificate for HTTPS

**Hardware**

- Storage space: raw data + generated hierarchy + temporary workspace

**Credentials**

- Credentials for remote downloads (e.g. `.cdsapir` for Climate Data Store)
- Credentials stored outside Git



# Edit POLARIS

### **Expand POLARIS Remote Data Access**

* Add a new dataset: [`HOW_TO_add-new-dataset.md`](storage/documentation/HOW_TO_add-new-dataset.md)
* Add a new repository: [`HOW_TO_add-new-repo.md`](storage/documentation/HOW_TO_add-new-repo.md)

### **Change buckets**
Buckets split the regular latitude/longitude projection of Earth into containers/sections. These buckets are used to narrow spatial searches. 

Edit `container_grid` in `config.yaml` to change its origin or latitude/longitude sizes. The sizes must divide the global longitude and latitude spans exactly.

After changing the bucket grid, regenerate every file under `storage/data/bucket_lookup`. Product files, canonical grids, and product IDs do not depend on bucket size and do not need to be rewritten.
```bash
python -m 
```

### **Update code or dependencies**

1. Stop the service
2. Pull the intended branch/commit
3. Re-run the editable Python installation if dependencies changed
4. Run `npm ci && npm run build` if frontend code or dependencies changed
5. Restart the web interface
6. Run tests and a small query

### **Local web development**

For local development see [api.md](api/README.md)