"""Stage a store update under the ingestion lock, sharing unchanged files."""

import fcntl
import os
import tempfile
from contextlib import contextmanager
from copy import copy
from pathlib import Path

from storage.limits import storage_budget


@contextmanager
def store_snapshot(settings, *, writing=False):
    """Keep readers on a single catalog and product snapshot during publication."""
    root = settings.products_dir.parent
    root.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if writing else fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def staged_store(settings, *, publish=True):
    """All store writers replace files, never edit them in place.

    Hard links keep the working set independent of existing product sizes.
    Discard preview stages. Otherwise publish the product index last and
    restore replaced files on an I/O error.
    """
    root = settings.products_dir.parent
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".ingest-") as work:
        stage = Path(work) / "new"
        previous = Path(work) / "old"
        staged = copy(settings)
        for field in (
            "products_dir",
            "catalogs_dir",
            "grids_dir",
            "datasets_catalog",
            "grids_catalog",
            "bucket_lookup_dir",
            "product_index",
        ):
            if hasattr(settings, field):
                relative = getattr(settings, field).relative_to(root)
                object.__setattr__(staged, field, stage / relative)

        paths = {
            settings.products_dir,
            settings.grids_dir,
            settings.datasets_catalog,
            settings.grids_catalog,
            settings.bucket_lookup_dir,
            root / "support",
            settings.product_index,
        }
        original = set()
        for path in paths:
            if not path.exists():
                continue
            files = path.rglob("*") if path.is_dir() else [path]
            for source in files:
                if not source.is_file():
                    continue
                key = source.relative_to(root)
                original.add(key)
                (stage / key).parent.mkdir(parents=True, exist_ok=True)
                os.link(source, stage / key)
        yield staged
        if not publish:
            return

        budget = storage_budget(staged)
        if budget.current_data_bytes > budget.storage_limit_bytes:
            raise ValueError(
                f"Storage limit exceeded before publication. Staged data require "
                f"{budget.current_data_bytes:,} bytes, limit {budget.storage_limit_bytes:,} bytes."
            )
        current = {item.relative_to(stage) for item in stage.rglob("*") if item.is_file()}
        updated = [
            key
            for key in current
            if key not in original or not (root / key).samefile(stage / key)
        ]
        index = settings.product_index.relative_to(root)
        with store_snapshot(settings, writing=True):
            applied = []
            try:
                for key in sorted(updated, key=lambda k: k == index) + sorted(original - current):
                    path = root / key
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if key in original:
                        (previous / key).parent.mkdir(parents=True, exist_ok=True)
                        os.link(path, previous / key)
                    if key in current:
                        (stage / key).replace(path)
                    else:
                        path.unlink()
                    applied.append(key)
            except BaseException:
                for key in reversed(applied):
                    if key in original:
                        (previous / key).replace(root / key)
                    else:
                        (root / key).unlink(missing_ok=True)
                raise
