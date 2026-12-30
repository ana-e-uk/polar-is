# POLARIS

POLARIS is a data management system for polar scientists. It provides a common interface for exploring and querying climate datasets from multiple repositories.

POLARIS manages data downloads, storage, and aggregation so users can focus on analyzing the data.

Access POLARIS through the University of Minnesota server using either interface.

* [Web interface](https://iharpv.cs.umn.edu) -- interactively explore, visualize, and download data.

* [Command-line interface](#command-line-interface) -- submit queries and download plots and data directly to your computer.


## Overview

POLARIS uses locally stored data to answer queries, favoring pre-aggregated data to minimize computation time. If observations are missing, POLARIS can request your approval to download them from their original repository.

POLARIS organizes stored data to reduce the amount of information read for each query.

* **Buckets** divide the Earth into geographic regions to narrow spatial searches.

* **Partitions** divide datasets into smaller files by space and time.

* **Hierarchy levels** store precomputed versions of the data at different spatial and temporal resolutions.

See the [system overview](DEV_docs.md#system-overview) for more information.


## Web interface

Open the [POLARIS Data Explorer](https://iharpv.cs.umn.edu).
1. **Explore available data.** Click **Available data** to view stored datasets, variables, geographic coverage, and time intervals.
2. **Choose a variable.** Leave Dataset on **All available** to search stored datasets, or choose one dataset to allow download requests. Filter by height, region or pressure level where applicable.
3. **Select a region.** Click **Draw region** and draw a rectangle on the map, or enter its geographic bounds.
4. **Select a time interval.** Enter the start and end dates.
5. **Configure the query.** Choose the spatial resolution, temporal resolution, function, and aggregation method.
6. Click **Run query.**

If data outside POLARIS storage are required, POLARIS displays the proposed download and its estimated size before proceeding.

Pin plots to compare results, open **Data citations** for source references, or use the **NetCDF** links under **Downloads** to save the data.


## Command-line interface

The POLARIS command-line interface (CLI) connects to the same server as the web interface. You can use it without maintaining a local copy of the climate datasets.

### Install
Requires Python 3.12 or newer and Git.
```bash
git clone https://github.com/ana-e-uk/polar-is.git
cd polar-is

python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

### Connect to POLARIS
```bash
.venv/bin/polar-is \
    --server https://iharpv.cs.umn.edu \
    --output ./polar-is-results
```

By default, the CLI connects to the University of Minnesota server unless `POLARIS_API_URL` is set. The `--output` option specifies where files will be downloaded.

### Submit a query
Use `catalog` to view supported repositories, datasets, and variables.
```text
Polar-is $ catalog
```

Create a data object that describes the data you want to explore.
```text
Polar-is $ data_object temp copernicusclimatedatastore era5_single_level 2m_temperature 2025-01-01 2025-01-31 Day 65 70 -50 -40 2 mean
```

Use the data object to generate plots or download data.

```text
Polar-is $ plot temp timeseries
Polar-is $ plot temp heatmap
Polar-is $ download temp
```

The first two commands download PNG plots. The last command downloads a NetCDF file containing the selected data. 

Enter `help` or `?` to list available commands.

See the [CLI documentation](api/README.md#command-line-interface) for the complete syntax and additional examples.

## Supported queries

POLARIS supports five query functions through the web interface and CLI.

| Function | Description | Example |
|---|---|---|
| `timeseries` | Aggregates values across the selected region for each timestamp. | How did Greenland's average temperature change throughout January? |
| `heatmap` | Aggregates values across the selected time interval for each spatial cell. | Where was the average temperature highest in January? |
| `find-time` | Returns timestamps whose aggregated values satisfy a condition. | On which days did the regional mean temperature exceed 273.15 K? |
| `find-area` | Returns spatial cells whose aggregated values satisfy a condition. | Where did the monthly mean temperature fall below 260 K? |
| `get-data` | Returns the selected spatial and temporal data at the requested resolution. | Download daily temperature observations for Greenland. |

### Query parameters
| Parameter | Description | Examples |
|---|---|---|
| Repository | Organization providing the dataset | Copernicus Climate Data Store |
| Dataset | Collection of observations | ERA5, CARRA, Combined |
| Variable | Physical quantity being measured | 2 m temperature, snowfall, surface pressure |
| Dataset parameters | Additional information identifying the observations | Height, region |
| Region | Geographic area of interest | Greenland, Northern Hemisphere |
| Time interval | Start and end of the requested period | January 1–31, 2025 |
| Spatial resolution | Size of the requested spatial cells | Source resolution, 2×, 4× |
| Temporal resolution | Interval represented by each timestamp | Source, hour, day, month, year |
| Function | Operation performed on the data | Heatmap, timeseries |
| Aggregation method | Method used to summarize values | Mean, minimum, maximum, sum |
| Predicate and threshold | Condition for find queries | `> 273.15`, `<= 260` |

Spatial coarseness is relative to the original dataset resolution. For example, ERA5 has a native resolution of $0.25^{\circ}$. A coarseness factor of 2 produces $0.5^{\circ}$ cells, and a factor of 4 produces $1^{\circ}$ cells.

All time intervals use UTC.

## Available datasets

POLARIS currently defines the following datasets.

| Dataset | Repository | Native spatial resolution | Temporal sampling | Variables |
|---|---|---|---|---|
| ERA5 Single Levels | Copernicus CDS | 0.25° | Hourly | Temperature, surface pressure, snowfall, precipitation, sea surface temperature, and others |
| CARRA Height Levels | Copernicus CDS | 2.5 km | Three-hourly analysis | Temperature and pressure at selected heights |
| CARRA Single Levels | Copernicus CDS | 2.5 km | Three-hourly | 2 m temperature in the east and west domains |
| CARRA Pressure Levels | Copernicus CDS | 2.5 km | Three-hourly | Cloud cover, geopotential and temperature at 70, 50, 30, 20 and 10 hPa in the east domain |
| CERRA Single Levels | Copernicus CDS | 5.5 km | Three-hourly | Snow depth and snowmelt |
| CERRA Daily | Copernicus CDS | 5.5 km | Daily | Total precipitation |
| E-OBS Daily Ensemble Mean | Copernicus CDS | 0.1° | Daily | Mean air temperature |
| MERRA-2 M2I1NXINT | NASA Earthdata | 0.5° latitude × 0.625° longitude | Hourly | Vertically integrated virtual potential temperature (THV) |
| EMSST | NOAA NCEI | 0.25° | Daily | Sea surface temperature |
| WHOI Climate Data Record | NOAA NCEI | 0.25° | Three-hourly | Sea surface temperature |
| Combined | POLARIS | 0.25° by default | Daily | Variables shared by compatible datasets |

The datasets and variables defined in POLARIS may have different amounts of data in storage. Open **Available data** in the web interface to check the coverage of the connected server.

### Combined dataset

POLARIS can combine observations of the same physical variable from multiple datasets. 

It places compatible observations on a common spatial grid and computes a weighted mean wherever sufficient observations from at least two distinct datasets available.

For example, a Combined sea surface temperature query can use overlapping observations from multiple climate datasets.

### Data citations

When using data obtained by POLARIS, cite the original datasets and identify the subset used in your analysis. The CLI prints citations after each successful data or plot download.

*NOAA Climate Data Record (CDR) of Sea Surface Temperature - WHOI, Version 2*

Clayson, Carol Anne; Brown, Jeremiah; and NOAA CDR Program (2016). NOAA Climate Data Record (CDR) of Sea Surface Temperature - WHOI, Version 2. Jan.1,2018 to Jan.31,2018. NOAA National Centers for Environmental Information. https://doi.org/10.7289/V5FB510W [2026].

*Ensemble Median Global sea surface temperature dataset from 1988-01-01 to 2019-02-28 (NCEI Accession 0187983)*

Tomita, Hiroyuki; Hihara, Tsutomu (2019). Ensemble Median Global sea surface temperature dataset from 1988-01-01 to 2019-02-28 (NCEI Accession 0187983). Jan.1,2018 to Jan.31,2018. NOAA National Centers for Environmental Information. Dataset. https://www.ncei.noaa.gov/archive/accession/0187983. Accessed 2026.

*The NOAA Merged Land Ocean Global Surface Temperature Analysis (NOAAGlobalTemp, formerly known as MLOST)*

Huang, B., X. Yin, M. J. Menne, R. Vose, NOAA Global Surface Temperature Dataset (NOAAGlobalTemp), Version 6.1.0. Jan.1,2018 to Jan.31,2018. NOAA National Centers for Environmental Information. https://doi.org/10.25921/vvaa-wq11.

*C3S Arctic Regional Reanalysis (CARRA)*

Schyberg H., Yang X., Køltzow M.A.Ø., Amstrup B., Bakketun Å., Bazile E., Bojarova J., Box J. E., Dahlgren P., Hagelin S., Homleid M., Horányi A., Høyer J., Johansson Å., Killie M.A., Körnich H., Le Moigne P., Lindskog M., Manninen T., Nielsen Englyst P., Nielsen K.P., Olsson E., Palmason B., Peralta Aros C., Randriamampianina R., Samuelsson P., Stappers R., Støylen E., Thorsteinsson S., Valkonen T., Wang Z.Q., (2020): Arctic regional reanalysis on single levels from 1991 to present. Copernicus Climate Change Service (C3S) Climate Data Store (CDS). DOI: 10.24381/cds.713858f6 (Accessed on 07-02-2026)
       
*ERA5 hourly data on single levels from 1940 to present*

Hersbach, H., Bell, B., Berrisford, P., Biavati, G., Horányi, A., Muñoz Sabater, J., Nicolas, J., Peubey, C., Radu, R., Rozum, I., Schepers, D., Simmons, A., Soci, C., Dee, D., Thépaut, J-N. (2023): ERA5 hourly data on single levels from 1940 to present. Copernicus Climate Change Service (C3S) Climate Data Store (CDS), DOI: 10.24381/cds.adbb2d47 (Accessed on 07-02-2026)

## Additional documentation

| Documentation | Description |
|---|---|
| [System overview](DEV_docs.md) | Main components, configuration, and development |
| [API](api/README.md) | Web interface, CLI, and server communication |
| [Query management](polaris/README.md) | Query processing, downloads, and monitoring |
| [Storage](storage/README.md) | Data organization, ingestion, and aggregation |

## Publications
**POLARIS data infrastructure**
- Yuchuan Huang, Ana Elena Uribe, Youssef Hussein, Kareem Eldahshoury,
Grant Ogren, Mohamed F. Mokbel. Polaris: An Interactive and Scalable
Data Infrastructure for Polar Science. PVLDB, 18(11): 4644 - 4652, 2025. doi:10.14778/3749646.3749719
- Artifacts: https://github.com/iharp3/Polaris-VLDB2025

**Shared index for heterogeneous polar datasets**
- Ana Elena Uribe and Mohamed F. Mokbel. 2026. A Shared Index for Het-
erogeneous Polar Datasets. In The 34th ACM International Conference on
Advances in Geographic Information Systems (SIGSPATIAL ’26), Novem-
ber 03–06, 2026, Riverside, CA, USA. ACM, New York, NY, USA, 4 pages.
https://doi.org/10.1145/3841645.3843382
- Code: https://github.com/ana-e-uk/polar-is
