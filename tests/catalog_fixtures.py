"""Build small catalog fixtures with the same keys and joins as ingestion."""

from storage.catalog import DatasetCatalogRecord, GridCatalogRecord, ProductIndexRecord
from storage.catalog_store import open_catalog
from storage.hierarchy import RESOLUTIONS


def read_products(settings):
    with open_catalog(settings) as catalog:
        return catalog.products()


def read_support(settings):
    with open_catalog(settings) as catalog:
        return catalog.support()


def read_datasets(settings):
    with open_catalog(settings) as catalog:
        return catalog.datasets()


def read_grids(settings):
    with open_catalog(settings) as catalog:
        return catalog.grids()


def seed_catalog(settings, dataset, records, *, support=None):
    first = records[0]
    gid = first["grid_id"]
    ny, nx = first["grid_y_stop"], first["grid_x_stop"]
    variant = DatasetCatalogRecord(**dataset)
    name = first["variable"]
    meta = dict(source_temporal_resolution="1H", spatial_resolution=1,
                aggregation="average", levels=[dict(time="source", space="source")])
    meta.update(variant.variables[name])
    info = dict(variable=name, grid_id=gid, phase_seconds=0, grid_y_start=0, grid_x_start=0,
                shape=[ny, nx], series_id=first.get("series_id", "fixture"))
    with open_catalog(settings, write=True) as catalog:
        catalog.save_grid(GridCatalogRecord(gid, "rectilinear", ny, nx, f"catalogs/grids/{gid}.nc"))
        catalog.save_variable(variant, info, meta)
        catalog.save_series(variant.dataset_variant_id, info)
        for record in records:
            row = ProductIndexRecord(**record).to_dict()
            row["series_id"] = info["series_id"]
            row["cadence"] = RESOLUTIONS.get(row["temporal_resolution"], meta["source_temporal_resolution"])
            catalog.save_product(row)
        if support:
            catalog.save_support(dict(info, month="2020-01", observations=[], day_revisions={},
                                      time_ranges=[], relative_path=support, size_bytes=0, revision="test"))
