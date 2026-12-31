"""Require explicit local inputs and prohibit live acquisition and regridding."""

import os
import sys
from unittest.mock import Mock

import pandas as pd
import pytest

from .local_data import ERA, extract, source_path


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    if not os.getenv("POLARIS_REAL_DATA"):
        pytest.skip("set POLARIS_REAL_DATA to the directory of local NetCDF files")
    monkeypatch.setitem(sys.modules, "cdsapi", Mock(Client=pytest.fail))
    monkeypatch.setitem(sys.modules, "xesmf", None)


@pytest.fixture(scope="session")
def era():
    if not os.getenv("POLARIS_REAL_DATA"):
        pytest.skip("set POLARIS_REAL_DATA to enable real data tests")
    assert source_path(ERA).is_file()
    return extract(ERA, "2025-01-01", "2025-01-03", slice(145, 153), slice(40, 48))


@pytest.fixture
def current_2025(monkeypatch):
    """Exercise current-year retention on the original 2025 provider timestamps."""
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period("2025-12", freq="M"))
