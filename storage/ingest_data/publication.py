"""Stage only files used by a batch, then publish its catalog last."""

import fcntl
import os
import shutil
import tempfile
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path

from storage.limits import storage_budget


@dataclass
class _Stage:
    root: Path
    linked: set[Path] = field(default_factory=set)
    files: dict[str, int | None] = field(default_factory=dict)


def store_path(settings, relative_path, *, required=True):
    """Link an existing dependency once on first use, leaving untouched files in place."""
    key = Path(relative_path)
    if key.is_absolute() or ".." in key.parts:
        raise ValueError(f"Invalid managed path: {relative_path}")
    path = settings.products_dir.parent / key
    stage = getattr(settings, "_stage", None)
    if stage and key not in stage.linked and not path.exists():
        source = stage.root / key
        if required:
            if not source.resolve().is_relative_to(stage.root.resolve()):
                raise ValueError(f"Managed path escapes the store: {relative_path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(source, path)
            stage.linked.add(key)
        elif source.exists():
            raise ValueError(f"Refusing to overwrite an unindexed file: {source}")
    if required and not path.is_file():
        raise FileNotFoundError(f"Missing managed file: {path}")
    return path


def _validate_changes(settings, changes):
    """Match catalog writes and withdrawals to the actual data files in this stage."""
    stage = settings._stage
    root = settings.products_dir.parent
    for key in changes:
        if key.parts[0] in ("products", "support") and str(key) not in stage.files:
            raise ValueError(f"Unindexed file change: {key}")
    for name, size in stage.files.items():
        key = Path(name)
        if size is None:
            if (root / key).exists() or (key not in stage.linked and (stage.root / key).exists()):
                raise ValueError(f"Retired file still exists: {key}")
        else:
            # A dependency flag may change without rewriting the existing support file.
            path = root / key if key in changes or key in stage.linked else stage.root / key
            if not path.is_file() or path.stat().st_size != size:
                raise ValueError(f"Missing or incorrectly sized managed file: {key}")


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
def staged_store(settings, *, publish=True, stage_cache=False):
    """All store writers replace files, never edit them in place.

    Share grid assets up front and link data tiles only on demand. Discard
    previews and restore replaced files on a publication error.
    """
    root = settings.products_dir.parent
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".ingest-") as work:
        stage = Path(work) / "new"
        previous = Path(work) / "old"
        staged = copy(settings)
        state = _Stage(root)
        object.__setattr__(staged, "_stage", state)
        for field in (
            "products_dir",
            "catalogs_dir",
            "grids_dir",
            "bucket_lookup_dir",
            "catalog_db",
        ):
            if hasattr(settings, field):
                relative = getattr(settings, field).relative_to(root)
                object.__setattr__(staged, field, stage / relative)

        staged.catalog_db.parent.mkdir(parents=True, exist_ok=True)
        # SQLite edits pages in place, so its inode must never be shared.
        if settings.catalog_db.exists():
            shutil.copyfile(settings.catalog_db, staged.catalog_db)
        shared = [settings.grids_dir, settings.bucket_lookup_dir]
        cache = settings.combined_dataset.get("cache_dir")
        if stage_cache and cache and Path(cache).is_relative_to(root):
            shared.append(Path(cache))
            config = dict(settings.combined_dataset, cache_dir=stage / Path(cache).relative_to(root))
            object.__setattr__(staged, "combined_dataset", config)
        for directory in shared:
            for source in directory.rglob("*"):
                if source.is_file():
                    store_path(staged, source.relative_to(root))
        yield staged
        current = {item.relative_to(stage) for item in stage.rglob("*") if item.is_file()}
        changes = state.linked - current
        changes.update(key for key in current
                       if key not in state.linked or not (root / key).samefile(stage / key))
        _validate_changes(staged, changes)
        if not publish:
            return

        budget = storage_budget(staged)
        if budget.current_data_bytes > budget.storage_limit_bytes:
            raise ValueError(
                f"Storage limit exceeded before publication. Staged data require "
                f"{budget.current_data_bytes:,} bytes, limit {budget.storage_limit_bytes:,} bytes."
            )
        index = settings.catalog_db.relative_to(root)
        with store_snapshot(settings, writing=True):
            applied = []
            try:
                for key in sorted(changes, key=lambda k: (k == index, k)):
                    path = root / key
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if path.exists():
                        (previous / key).parent.mkdir(parents=True, exist_ok=True)
                        os.link(path, previous / key)
                    if key in current:
                        (stage / key).replace(path)
                    else:
                        path.unlink()
                    applied.append(key)
            except BaseException:
                for key in reversed(applied):
                    if (previous / key).exists():
                        (previous / key).replace(root / key)
                    else:
                        (root / key).unlink(missing_ok=True)
                raise
