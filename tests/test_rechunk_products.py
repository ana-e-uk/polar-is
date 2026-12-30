from test_ingest_data import _settings, _write_existing_store
from tests.catalog_fixtures import read_products

import numpy as np
import xarray as xr

from tests.update_rechunk_products import rechunk_products


def test_rechunk_products_preserves_values_and_bounds_spatial_chunks(tmp_path):
    settings = _settings(tmp_path)
    product_path = _write_existing_store(settings, create_product=True)
    original = xr.Dataset({
        "value": (
            ("timestamp", "y", "x"),
            np.arange(2 * 32 * 64, dtype=np.float32).reshape(2, 32, 64),
        ),
    })
    original.to_netcdf(
        product_path,
        encoding={"value": {"chunksizes": (1, 32, 64)}},
    )
    paths = rechunk_products(settings, target_chunk_bytes=16 * 1024)

    assert paths == (product_path,)
    row, = read_products(settings)
    assert row["size_bytes"] == product_path.stat().st_size and row["revision"]
    with xr.open_dataset(product_path) as rewritten:
        xr.testing.assert_equal(rewritten, original)
        assert rewritten["value"].encoding["chunksizes"] == (2, 32, 64)
