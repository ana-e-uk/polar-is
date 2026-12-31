"""Run the phase-zero checks on a tiny, disposable grid without any provider access."""

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
import xarray as xr

from polaris.config import get_settings
from storage.grid_topology import CARRA_DOMAINS, add_rectilinear_bounds
from storage.hierarchy import DAILY_SAMPLES, FREQUENCIES
from storage.ingest_data.combine_data import combine_data
from storage.initialize.pilot import select_pilot, verify_pilot
from storage.initialize.schedule import Span
from tests.integration.local_data import ingest


def _spans(root):
    settings = get_settings()
    for line, dataset, alias, year in (
        (1, "merra2_m2i1nxint", "THV", 2015), (3, "carra_pressure_level", "t", 2015),
        (4, "carra_pressure_level", "t", 2015), (11, "era5_single_level", "t2m", 2026),
        (33, "era5_single_level", "t2m", 2025), (37, "whoi_cdr", "sea_surface_temperature", 2020),
        (48, "era5_single_level", "sd", 2024), (53, "era5_single_level", "tp", 2024),
        (74, "carra_single_level", "t2m", 2025), (74, "carra_single_level", "t2m", 2022),
    ):
        repo = next(r for r, d in settings.name_docs.items() if dataset in d)
        definition = settings.name_docs[repo][dataset]
        params = dict(region="east") if dataset.startswith("carra") else {}
        if line in (3, 4):
            params["pressure_level"] = 70 if line == 3 else 50
        path = root / f"{line}.nc"
        row = dict(dataset=dataset, repository=repo, variable=alias, additional_parameters=params,
                   temporal_resolution=definition["temporal_sampling"][0],
                   spatial_resolution=definition["grid"]["resolution"][0],
                   aggregation="accumulated" if line == 53 else "average", file_paths=[str(path)])
        yield Span(1, line, row, path, definition["variables"][alias],
                   pd.Timestamp(str(year)), pd.Timestamp(str(year + 1)), "1 month")


def test_pilot_selection_is_bounded_and_checks_selectors(tmp_path):
    spans = list(_spans(tmp_path))
    pilot = select_pilot(spans)
    assert len(pilot) == 9 and all(s.phase == 0 and 1 <= (s.stop-s.start).days <= 3 for s in pilot)
    assert [s.start.year for s in pilot if s.line == 74] == [2025]
    with pytest.raises(ValueError, match="inventory line 1"):
        select_pilot(spans[1:])
    spans[1].record["additional_parameters"]["pressure_level"] = 50
    with pytest.raises(ValueError, match="pressure level"):
        select_pilot(spans)


def test_pilot_checks_published_values_and_never_uses_combined_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("POLARIS_DATA_ROOT", str(tmp_path / "data"))
    settings = get_settings.__wrapped__()
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2027-01", freq="M"))
    monkeypatch.setitem(CARRA_DOMAINS, "east", (4, 4))
    template = add_rectilinear_bounds(xr.Dataset(coords={
        "latitude": ("y", 69.75 + .25 * np.arange(4)),
        "longitude": ("x", 9.75 + .25 * np.arange(4)),
    }))
    monkeypatch.setattr("storage.ingest_data.incremental.era5_template", lambda: template)
    spans = select_pilot(list(_spans(tmp_path)))
    for s in spans:
        cadence = s.record["temporal_resolution"]
        count = DAILY_SAMPLES[cadence] * (s.stop - s.start).days
        values = np.broadcast_to((s.line + np.arange(count))[:, None, None], (count, 4, 4))
        first = s.start + pd.Timedelta(minutes=90) if s.line == 37 else s.start
        data = xr.DataArray(values.astype(float), dims=("time", "latitude", "longitude"),
                            coords=dict(time=pd.date_range(first, periods=count, freq=FREQUENCIES[cadence]),
                                        latitude=template.latitude.values, longitude=template.longitude.values),
                            attrs=dict(units="degree_Celsius" if s.line == 37 else "K"))
        if s.line in (3, 4):
            data = data.expand_dims(pressure_level=[s.record["additional_parameters"]["pressure_level"]])
            data.pressure_level.attrs["units"] = "hPa"
        data.to_dataset(name=s.record["variable"]).to_netcdf(s.path)
    source = replace(settings, combined_dataset=dict(settings.combined_dataset, enabled=False))
    ingest(source, *(s.record for s in spans))
    with pytest.raises(ValueError, match="one complete cell"):
        verify_pilot(settings, spans)
    combine_data(settings=settings)
    verify_pilot(settings, spans)
    # The verification must read the archive values rather than compare stored peers.
    with xr.open_dataset(spans[0].path) as ds:
        changed = ds.load() + 1
    changed.to_netcdf(spans[0].path)
    with pytest.raises(ValueError, match="differs from source on line 1"):
        verify_pilot(settings, spans)
