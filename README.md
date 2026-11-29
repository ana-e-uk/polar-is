# POLARIS

POLARIS is a software layer that manages data for polar scientists.

With POLARIS, you can explore climate datasets without going through the download process of remote repositories.

* Web interface: https://iharpv.cs.umn.edu.
* Command-line interface [setup](#command-line-interface-setup)
* Supported queries [list](#supported-queries)
* Available data [citations](#citations-for-data-in-polaris)


Additional documentation:
* [General overview](DEV_docs.md) - outlines POLARIS pipeline, defines terms used throughout code.
    * [Storage](storage/README.md) - implementation details.
    * [API](api/README.md) - describes web and command-line interface.
* [Create a local version of POLARIS](#create-a-local-version-of-polaris) instructions.
* [Publications](#publications) related to POLARIS.

## Command-line interface setup
1. Download this repository to install command-line interface.
```bash
git clone https://github.com/ana-e-uk/polar-is.git
cd polar-is
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

2. Connect to the default (University of Minnesota Data Management Lab) server.
```bash
.venv/bin/polar-is \
  --output ./polar-is-results
```

Run `help` or `?` to see a list of commands. See command-line [docs](api/documentation/command-line.md) for more information.

## Supported queries
A query can be made using the CLI and the web interface.

Queries answered from *data already in POLARIS* will be interactive. 

Queries needing *data **not in** POLARIS* must first download data and will take a variable amount of time.

**Functions:**

| Function | Result |
|---|---|
| `get-data` | Selected time × space data |
| `timeseries` | Spatially collapses the region; one value per timestamp |
| `heatmap` | Temporally collapses the interval; one value per cell |
| `find-time` | Full timeseries plus a Boolean `matches` array |
| `find-area` | Full heatmap plus a Boolean `matches` array |

| **Query parameter** | **Example** |
|---|---|
| Variable | 2 meter temperature, sea surface temperature, surface pressure, snowfall, ice temperature layer, ... |
| Region | [min lat, max lat, min lon, max lon], Northern hemisphere [0,90,-180,180], Greenland [], ... |
| Time interval | (2000, 2025), (1940-1995), (September 2005, March 2006), March 12, 1976, ... |
| Region coarseness | also resolution: coarseness factor 1 (*source* resolution), coarseness factor 2, ... |
| Time unit | also cadence, resolution: 10-minute, hourly, 3 houly, daily, monthly, yearly, ... |
| Function | heatmap, timeseries, ... |
| Aggregation method | mean, maximum, minimum |
| **OPTIONAL** |  |
| Predicate | >, <, =, ≠, ... |
| Repository | Copernicus Climate Data Store, NASA EarthData, ... |
| Dataset | ERA5, CARRA, WHOI, ... |
| Dataset parameters | height, domain, ... |

## Citations of data in POLARIS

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


## Create a local version of POLARIS
Create a copy of POLARIS to manage the data in your local storage.

1. Download this repository and install `polar-is`.
    ```bash
    git clone https://github.com/ana-e-uk/polar-is.git
    cd polar-is
    python3 -m venv .venv
    .venv/bin/python -m pip install -e .
    ```

2. Create `storage/data/data_to_manage.json`. This file lists the data you want to download or already have in local storage. 

3. Check the initial parameters to tailor POLARIS to your data and storage.
    | Main files with system parameters | Contents |
    |---|---|
    | `config.py` | * Dataset definitions <br>* Variable mappings<br>* Interface-facing titles for variables, repos, etc.<br>* Reducers<br>* Limits<br>* Combined policy |
    | `aggregate_data.py` | * Temporal/spatial product policy |
    | `api/interface/frontend/src` | * Web controls and layout |
    | `api/interface/frontend/app.py` | * API routes and authentication |
    | `storage/bucket_lookup.py` | * Buckets to grids mapping |
    | `storage/catalog.py` | * Grid catalog definitions |
    | `storage/space_containers.py` | * Bucket definitions |

4. Run `ingest_data.py`. This will:
    * **Polulate the `data/` directory** that will store the catalogs, grids, and products of your data.
    * **Donwload data** requested in `data_to_manage.json` or check local data exists. Adds dato `download_data.jsonl` when data is confirmed to be in storage.
    * **Ingest the data** into POLARIS.
    ```bash
    python -m storage.ingest_data.ingest_data
    ```

Like the POLARIS you can access online or through a CLI, a local POLARIS will:
- Pre-compute coarser spatial and temporal resolutions to speed-up common queries like heatmaps, timeseries, and filter queries. 
- Handle the initial remote repository data requests and data downloads for all the repositories you have access to.
- Handle additional data download needed for a query.
- Provide a CLI and interface to explore your data.
    - *Connect to Local server:*
    ```bash 
    .venv/bin/polar-is --server http://127.0.0.1:8000 --output ./polar-is-results
    ```


## Publications
**POLARIS data infrastructure paper:**
- Yuchuan Huang, Ana Elena Uribe, Youssef Hussein, Kareem Eldahshoury,
Grant Ogren, Mohamed F. Mokbel. Polaris: An Interactive and Scalable
Data Infrastructure for Polar Science. PVLDB, 18(11): 4644 - 4652, 2025.
doi:10.14778/3749646.3749719
- Artifacts: https://github.com/iharp3/Polaris-VLDB2025

**POLARIS updated shared index:**
- Ana Elena Uribe and Mohamed F. Mokbel. 2026. A Shared Index for Het-
erogeneous Polar Datasets. In The 34th ACM International Conference on
Advances in Geographic Information Systems (SIGSPATIAL ’26), Novem-
ber 03–06, 2026, Riverside, CA, USA. ACM, New York, NY, USA, 4 pages.
https://doi.org/10.1145/3841645.3843382
- Code: https://github.com/ana-e-uk/polar-is 