from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import xarray as xr

from storage.grid_topology import add_rectilinear_bounds, era5_template
from storage.ingest_data.combine_data import (
    combine_daily_arrays,
    regrid_daily_to_target,
    xesmf_grid,
)


def _field(timestamps, value, *, missing=()):
    values = np.full((len(timestamps), 2, 2), value, dtype=float)
    for time_index, y, x in missing:
        values[time_index, y, x] = np.nan
    return xr.DataArray(
        values,
        dims=("timestamp", "y", "x"),
        coords={"timestamp": timestamps},
        attrs={"units": "K"},
    )


def _rectilinear_dataset(timestamps, value, *, missing=()):
    data = _field(timestamps, value, missing=missing).to_dataset(name="sea_surface_temperature")
    data = data.assign_coords(
        latitude=("y", [0.0, 0.25], {"standard_name": "latitude"}),
        longitude=("x", [0.0, 0.25], {"standard_name": "longitude"}),
    )
    return add_rectilinear_bounds(data)


def test_equal_weight_combination_requires_two_values():
    first = xr.DataArray(
        [[[2.0]], [[4.0]]],
        dims=("timestamp", "y", "x"),
        coords={"timestamp": pd.date_range("2020-01-01", periods=2)},
    )
    second = xr.DataArray(
        [[[6.0]], [[np.nan]]],
        dims=("timestamp", "y", "x"),
        coords={"timestamp": pd.date_range("2020-01-01", periods=2)},
    )

    combined, source_count = combine_daily_arrays([first, second], [1.0, 1.0])

    np.testing.assert_allclose(combined.values[:, 0, 0], [4.0, np.nan])
    np.testing.assert_array_equal(source_count.values[:, 0, 0], [2, 1])


def test_rectilinear_grid_asset_retains_bounds_and_cell_area():
    data = _rectilinear_dataset(pd.date_range("2020-01-01", periods=1), 1.0)

    grid = xesmf_grid(data)

    assert grid["lat_b"].shape == (3,)
    assert grid["lon_b"].shape == (3,)
    assert grid["cell_area"].dims == ("y", "x")
    assert bool((grid["cell_area"] > 0).all())
    assert grid["cell_area"].attrs["units"] == "m2"
    assert bool((grid["domain_mask"] == 1).all())


def test_era5_remapping_stops_at_both_poles():
    grid = xesmf_grid(era5_template())
    np.testing.assert_allclose(grid.lat_b.values[[0, 1, -2, -1]], [-90, -89.875, 89.875, 90])
    assert np.all(np.diff(grid.lat_b.values) > 0)
    assert np.all(grid.cell_area.values[[0, -1]] > 0)


def test_conservative_remap_uses_the_weight_geometry_for_totals(tmp_path, monkeypatch):
    from storage.ingest_data import combine_data

    source = _rectilinear_dataset(pd.date_range("2020-01-01", periods=1), 1.0)
    target = add_rectilinear_bounds(xr.Dataset(coords={
        "latitude": ("y", [0.125]), "longitude": ("x", [0.125]),
    }))
    # Model a projection where the four source cells have unequal spherical areas.
    areas = xr.DataArray([[1., 2.], [3., 4.]], dims=("y", "x"))
    calls = []

    def cell_area(grid):
        calls.append(grid.sizes["x"])
        return areas if grid.sizes["x"] == 2 else xr.DataArray([[10.]], dims=("y", "x"))

    def operator(source, target, method, filename, **kwargs):
        Path(filename).touch()

        def remap(values):
            return ((values * areas).sum(("y", "x")) / 10).expand_dims(y=1, x=1)
        return remap

    xe = SimpleNamespace(Regridder=operator, util=SimpleNamespace(cell_area=cell_area))
    monkeypatch.setattr(combine_data, "_load_xesmf", lambda: xe)
    monkeypatch.setattr(combine_data, "_REMAP_AREAS", {})
    for factor in [1, 2]:
        values = xr.DataArray([[10., 2.], [np.nan, 4.]], dims=("y", "x")) * factor
        result = regrid_daily_to_target(values, source, target, tmp_path, "conservative")
        np.testing.assert_allclose(result, [[16. * factor]])
    assert calls == [2, 1]


def test_regrid_operator_and_grid_assets_are_reused(tmp_path, monkeypatch):
    data = _rectilinear_dataset(pd.date_range("2020-01-01", periods=1), 1.0)
    calls = []

    class FakeRegridder:
        def __init__(self, source, target, method, filename, reuse_weights=False, **kwargs):
            calls.append(reuse_weights)
            if not reuse_weights:
                Path(filename).write_text("weights")

        def __call__(self, values, **kwargs):
            return values.assign_coords(
                crs=xr.DataArray(
                    0,
                    attrs={"grid_mapping_name": "lambert_conformal_conic"},
                ),
                source_only=xr.DataArray("discard me"),
            )

    fake_xesmf = SimpleNamespace(Regridder=FakeRegridder, __version__="test")
    monkeypatch.setattr("storage.ingest_data.combine_data._load_xesmf", lambda: fake_xesmf)

    for _ in range(2):
        result = regrid_daily_to_target(
            data["sea_surface_temperature"],
            data,
            data,
            tmp_path,
            "bilinear",
        )
        assert result.shape == data["sea_surface_temperature"].shape
        assert "crs" not in result.coords
        assert "source_only" not in result.coords

    assert calls == [False, True]
    assert not (tmp_path / "grids").exists()
    assert len(list((tmp_path / "weights").glob("*.nc"))) == 1
    assert len(list((tmp_path / "weights").glob("*.json"))) == 1
