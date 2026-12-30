"""Atomically rechunk existing product partitions for regional reads."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

import xarray as xr

from polaris.config import Settings, get_settings
from storage.catalog_store import open_catalog
from storage.ingest_data.ingest_data import _ingestion_lock
from storage.ingest_data.product_partitions import _chunk_encoding
from storage.ingest_data.publication import staged_store, store_path


def rechunk_product_file(path: Path, target_chunk_bytes: int) -> None:
    """Rewrite one file beside itself, then replace it only after validation."""
    temporary = path.with_name(f".{path.name}.rechunking")
    try:
        with xr.open_dataset(path, chunks={}) as source:
            expected_sizes = dict(source.sizes)
            expected_variables = set(source.variables)
            source.to_netcdf(
                temporary,
                encoding=_chunk_encoding(source, target_chunk_bytes),
            )
        with xr.open_dataset(temporary) as rewritten:
            if dict(rewritten.sizes) != expected_sizes:
                raise ValueError(f"Rechunk changed dimensions in {path}")
            if set(rewritten.variables) != expected_variables:
                raise ValueError(f"Rechunk changed variables in {path}")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def rechunk_products(
    settings: Settings | None = None,
    *,
    target_chunk_bytes: int = 4 * 1024 * 1024,
) -> tuple[Path, ...]:
    """Refresh sizes and revisions in the same staged transaction as the rechunked files."""
    settings = settings or get_settings()
    if not settings.catalog_db.is_file():
        return ()
    paths = []
    with _ingestion_lock(settings), staged_store(settings) as staged:
        with open_catalog(staged, write=True) as catalog:
            for row in catalog.products():
                path = store_path(staged, row["relative_path"])
                rechunk_product_file(path, target_chunk_bytes)
                with path.open("rb") as stream:
                    row["revision"] = hashlib.file_digest(stream, "sha256").hexdigest()
                row["size_bytes"] = path.stat().st_size
                catalog.save_product(row)
                paths.append(settings.products_dir.parent / row["relative_path"])
    return tuple(paths)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--target-mib",
        type=int,
        default=4,
        help="maximum uncompressed target chunk size in MiB (default: 4)",
    )
    arguments = parser.parse_args()
    paths = rechunk_products(target_chunk_bytes=arguments.target_mib * 1024 * 1024)
    print(f"Rechunked {len(paths)} indexed product files.")


if __name__ == "__main__":
    main()
