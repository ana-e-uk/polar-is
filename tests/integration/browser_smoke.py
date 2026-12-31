"""Opt-in Firefox test of the built frontend on a temporary loopback-only store."""

import os
from pathlib import Path
from queue import Queue
import shutil
import socket
import subprocess
import threading

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
import numpy as np
import pandas as pd
import pytest
import uvicorn

from api.interface.app import api_settings, app, frontend_dist
from storage.ingest_data.downloaded_manifest import _read_jsonl
from .local_data import CDS, ERA, ingest, record, reference, store


# Drive ordinary React controls, then inspect the plotted points and NetCDF link.
SMOKE = """
<script type="module">
const delay = () => new Promise(resolve => setTimeout(resolve, 80));
async function until(selector) {
  for (let n=0; n<250; n++) {
    const el = document.querySelector(selector);
    if (el) return el;
    await delay();
  }
  throw Error(selector + " " + document.body.innerText.slice(-500));
}
async function set(el, value) {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set.call(el, value);
  el.dispatchEvent(new Event(el.tagName === "SELECT" ? "change" : "input", {bubbles:true}));
  await delay();
}
async function checkResize() {
  const panel = document.querySelector(".spatial-plot");
  const width = panel.clientWidth;
  document.querySelector(".sidebar-collapse-button").click();
  for (let n = 0; n < 50; n++) {
    await delay();
    const svg = panel.querySelector(".main-svg");
    if (panel.clientWidth > width && svg && Math.abs(svg.clientWidth - panel.clientWidth) < 2) break;
    if (n === 49) throw Error("Plot did not expand with its panel");
  }
  document.querySelector(".sidebar-reopen-button").click();
  await delay();
}
async function colorScales() {
  await until(".spatial-plot-card:nth-child(2) .heatmaplayer image");
  return [...document.querySelectorAll(".spatial-plot")].map(({data}) => [data[0].zmin, data[0].zmax]);
}
window.confirm = () => {throw Error("unexpected acquisition")};
let result;
try {
  await until('option[value="era5_single_level"]');
  await set(document.querySelectorAll("select")[1], "era5_single_level");
  const time = [...document.querySelectorAll(".segmented-field")]
    .find(field => field.querySelector("legend").textContent === "Time resolution");
  [...time.querySelectorAll("button")].find(button => button.textContent.startsWith("Source")).click();
  await delay();
  const inputs = document.querySelectorAll('input[type="date"], .bounds-grid input');
  const values = ["2025-01-01", "2025-01-03", "53.75", "52", "10", "11.75"];
  for (let i=0; i<values.length; i++) await set(inputs[i], values[i]);
  document.querySelector(".sidebar-run-button").click();
  const plot = await until(".time-plot-card .js-plotly-plot .main-svg");
  const response = await fetch((await until(".download-card a")).href);
  result = {values:plot.closest(".js-plotly-plot").data[0].y, type:response.headers.get("content-type")};
  document.querySelector(".citation-button").click();
  result.citation = (await until(".citation-dialog[open] a")).href;
  document.querySelector(".citation-dialog button").click();
  await checkResize();
  await set(document.querySelectorAll("select")[1], "");
  [...document.querySelectorAll(".segmented-control button")]
    .find(button => button.textContent.toLowerCase() === "heatmap").click();
  await delay();
  document.querySelector(".sidebar-run-button").click();
  const heatmap = await until(".spatial-plot .heatmaplayer image");
  result.heatmap = heatmap.closest(".js-plotly-plot").data[0].z;
  result.separate = await colorScales();
  await checkResize();
  document.querySelector(".shared-scale input").click();
  await delay();
  result.shared = await colorScales();
} catch (error) {result = {error:String(error)}}
await fetch("/report", {method:"POST", headers:{"Content-Type":"application/json"},
                       body:JSON.stringify(result)});
</script>
"""


@pytest.mark.parametrize("year, factor", [(2025, 1), (2026, 2)])
def test_browser(tmp_path, era, monkeypatch, year, factor):
    monkeypatch.setattr("storage.hierarchy.current_utc_month", lambda: pd.Period(year=year, month=12, freq="M"))
    s = store(tmp_path / "data")
    # A second dataset with distinct values makes independently chosen ranges visible.
    s.combined_dataset["enabled"] = False
    s.name_docs[CDS]["shifted"] = dict(s.name_docs[CDS][ERA], display_name="Shifted test dataset")
    shifted = era.copy(deep=True)
    shifted.t2m.values[:] += 100
    ingest(s, record(tmp_path / "sample.nc", era),
           dict(record(tmp_path / "shifted.nc", shifted), dataset="shifted"))
    monkeypatch.setenv("POLARIS_ACCESS_MODE", "anonymous")
    monkeypatch.setitem(app.dependency_overrides, api_settings, lambda: s)
    wrapper = FastAPI()
    reports = Queue()

    @wrapper.get("/smoke")
    def smoke():
        page = (frontend_dist / "index.html").read_text()
        return HTMLResponse(page.replace("</body>", SMOKE + "</body>"), headers={
            "Content-Security-Policy": "img-src 'self' data: blob:; connect-src 'self'"
        })

    @wrapper.post("/report")
    def report(payload: dict):
        reports.put(payload)

    wrapper.mount("/", app)
    profile = tmp_path / "firefox"
    profile.mkdir()
    (profile / "user.js").write_text(
        'user_pref("network.proxy.type", 1);\n'
        'user_pref("network.proxy.http", "127.0.0.1");\n'
        'user_pref("network.proxy.http_port", 1);\n'
        'user_pref("network.proxy.ssl", "127.0.0.1");\n'
        'user_pref("network.proxy.ssl_port", 1);\n'
        'user_pref("network.proxy.no_proxies_on", "localhost,127.0.0.1");\n'
    )
    firefox = os.environ.get("FIREFOX") or shutil.which("firefox") or (
        "/Applications/Firefox.app/Contents/MacOS/firefox"
    )
    assert Path(firefox).exists()
    server = uvicorn.Server(uvicorn.Config(wrapper, lifespan="off", log_level="warning"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/smoke"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            with subprocess.Popen([firefox, "--headless", "--no-remote", "--width", "1320",
                                   "--profile", profile, url]) as proc:
                try:
                    result = reports.get(timeout=60)
                finally:
                    proc.terminate()
        finally:
            server.should_exit = True
            thread.join(timeout=5)
    assert "error" not in result, result
    assert result["type"] == "application/x-netcdf"
    assert result["citation"] == "https://doi.org/10.24381/cds.adbb2d47"
    queries = [entry["query"] for entry in _read_jsonl(s.query_log)]
    assert [(q["function"], q["coarseness_factor"]) for q in queries] == [
        ("timeseries", factor), ("heatmap", factor), ("heatmap", factor)]
    low, high = result["separate"]
    assert low[1] < high[0]
    assert result["shared"] == [[low[0], high[1]]] * 2
    np.testing.assert_allclose(result["values"], reference(era, 8).ravel())
    np.testing.assert_allclose(result["heatmap"], reference(era, factor).mean(0))
