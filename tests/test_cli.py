from unittest.mock import Mock

import pytest

from api.command_line.cli import PolarIsCLI
from api.command_line.data_object import DataObject
from polaris.config import get_settings


@pytest.mark.parametrize("command,kind", [("download", "netcdf"), ("plot", "png")])
def test_cite_successful_downloads_only(command, kind, capsys, tmp_path):
    client = Mock()
    client.create_job.return_value = {"job_id": "example"}
    citation = get_settings().name_docs["noaancei"]["emsst"]["citation"]
    client.wait_for_job.return_value = {
        "groups": [{"group_id": "a", "data_url": "file.nc", "png_url": "plot.png"}],
        "result": {"groups": [{"group_id": "a", "citations": [citation], "citation_note": "Daily sources"}]},
    }
    cli = PolarIsCLI(client, tmp_path)
    cli.onecmd("data_object sst noaancei emsst sea_surface_temperature "
               "2020-01-01 2020-01-02 Day 0 20 0 40 1 mean")
    line = "download sst" if command == "download" else "plot sst timeseries"
    cli.onecmd(line)
    assert client.create_job.call_args.args[1] == [kind]
    output = capsys.readouterr().out
    assert output.count(citation) == output.count("Daily sources") == 1
    client.download.side_effect = FileExistsError("already downloaded")
    cli.onecmd(line)
    assert citation not in capsys.readouterr().out


def test_data_object_builds_current_query_shape():
    obj = DataObject(
        name="sst",
        repository="noaancei",
        dataset="emsst",
        variable="sea_surface_temperature",
        time_start="2020-01-01",
        time_end="2020-01-02",
        time_unit="Day",
        south=0,
        north=20,
        west=0,
        east=40,
        coarseness_factor=1,
        aggregation_method="mean",
    )

    assert obj.query("find_area", predicate=">", filter_value=281) == {
        "repository": "noaancei",
        "dataset": "emsst",
        "variable": "sea_surface_temperature",
        "region": {"west": 0, "east": 40, "south": 0, "north": 20},
        "time_start": "2020-01-01",
        "time_end": "2020-01-02",
        "time_unit": "Day",
        "coarseness_factor": 1,
        "function": "find-area",
        "aggregation_method": "mean",
        "additional_parameters": {},
        "predicate": ">",
        "filter_value": 281,
    }
