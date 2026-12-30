"""Compute capacity-based limits for one Polaris store and download batch."""

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import shutil

from storage.catalog_store import open_catalog


def storage_bytes(settings):
    """Combine transactional data totals with the small set of shared assets."""
    root = settings.products_dir.parent
    paths = [settings.catalogs_dir, settings.bucket_lookup_dir, settings.catalog_db]
    if not settings.grids_dir.is_relative_to(settings.catalogs_dir):
        paths.append(settings.grids_dir)
    managed = 0
    if settings.catalog_db.is_file():
        with open_catalog(settings) as catalog:
            managed = catalog.managed_file_bytes()
    else:
        # Account for files in an uninitialized store without creating a catalog.
        paths.extend([settings.products_dir, root / "support"])
    if settings.combined_dataset.get("cache_dir"):
        paths.append(Path(settings.combined_dataset["cache_dir"]))
    files = {p for base in paths for p in (base.rglob("*") if base.is_dir() else [base])
             if p.is_file()}
    return managed + sum(path.stat().st_size for path in files)


@dataclass(frozen=True)
class StorageBudget:
    """Byte limits at the time of a review, download or staged publication."""

    total_storage_bytes: int
    current_data_bytes: int
    storage_limit_bytes: int
    download_limit_bytes: int

    def blocking_reason(self, download_bytes, storage_bytes):
        """Explain which limit prevents starting a batch, if any."""
        room = max(0, self.storage_limit_bytes - self.current_data_bytes)
        if storage_bytes > room:
            return (f"Storage limit exceeded. Estimated new data require {storage_bytes:,} "
                    f"bytes and {room:,} bytes remain under the storage limit.")
        if download_bytes > self.download_limit_bytes:
            return (f"Download limit exceeded. Estimated download is {download_bytes:,} "
                    f"bytes and this batch allows {self.download_limit_bytes:,} bytes.")
        return None


def _limit(config, name, base, default):
    """Round a configured percentage down to bytes and honor a stricter fixed cap."""
    percent = config.get(f"{name}_limit_percent", default)
    if type(percent) not in (int, float) or not 0 <= percent <= 100:
        raise ValueError(f"access.{name}_limit_percent must be between 0 and 100")
    value = int(base * Fraction(str(percent)) / 100)
    ceiling = config.get(f"{name}_bytes")
    if ceiling is None:
        return value
    if type(ceiling) is not int or ceiling < 0:
        raise ValueError(f"access.{name}_bytes must be a nonnegative integer")
    return min(value, ceiling)


def storage_budget(settings, *, used=None):
    """Use the data volume capacity or an explicit allocation, even before first ingest."""
    config = getattr(settings, "access", {})
    total = config.get("total_storage_bytes")
    if total is None:
        root = settings.products_dir.parent.resolve()
        while not root.exists():
            root = root.parent
        total = shutil.disk_usage(root).total
    if type(total) is not int or total <= 0:
        raise ValueError("access.total_storage_bytes must be a positive integer or null")
    if used is None:
        used = storage_bytes(settings)
    available = max(0, total - used)
    return StorageBudget(total, used, _limit(config, "storage", total, 75),
                         _limit(config, "download", available, 10))
