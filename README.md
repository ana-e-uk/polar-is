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

Select one dataset, its required parameters and a canonical variable. POLARIS
chooses the coarsest stored products that can answer the operation correctly
and resamples finer cells where needed. If some data are unavailable, review
the proposed provider request before downloading. You can also use available
results alone or explicitly allow labelled coarse estimates. See the
[access policy and query monitor](storage/README.md#query-access).

**Functions:**

| Function | Result |
|---|---|
| `get-data` | Selected time × space data |
| `timeseries` | Spatially collapses the region; one value per timestamp |
| `heatmap` | Temporally collapses the interval; one value per cell |
| `find-time` | Only passing timestamps and values |
| `find-area` | Only passing cell coordinates and values |

| **Query parameter** | **Example** |
|---|---|
| Variable | 2 meter temperature, sea surface temperature, surface pressure, snowfall, ice temperature layer, ... |
| Region | [min lat, max lat, min lon, max lon], Northern hemisphere [0,90,-180,180], Greenland [], ... |
| Time interval | (2000, 2025), (1940-1995), (September 2005, March 2006), March 12, 1976, ... |
| Region coarseness | also resolution: coarseness factor 1 (*source* resolution), coarseness factor 2, ... |
| Time unit | Source, Hour, Day, Month, Year |
| Function | heatmap, timeseries, ... |
| Aggregation method | mean, sum, max, min |
| Dataset | ERA5, CARRA, Combined |
| Dataset parameters when applicable | height, region |
| Repository if ambiguous | Copernicus Climate Data Store |
| Predicate and threshold for find queries | > 281, ≤ 275 |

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

1. Download this repository and install `polar-is` with Python 3.12 or newer.
    ```bash
    git clone https://github.com/ana-e-uk/polar-is.git
    cd polar-is
    python3 -m venv .venv
    .venv/bin/python -m pip install -e .
    .venv/bin/python -m pip check
    ```

2. Prepare a management policy and local manifest or Copernicus request using the
   [v1 ingestion guide](storage/README.md). The [default policy](storage/README.md#configure-ingestion)
   stores native factor-1 observations for the current UTC calendar year and
   coarser products for every year. Start with a fresh storage root. The driver
   creates the configured directories. Existing stores from earlier layouts must
   be kept separate.
3. Optionally [estimate ingestion time and storage](storage/README.md#estimate-time-and-storage-before-ingestion).
   Run the ingestion driver with your own input paths.

   ```bash
   .venv/bin/python -m storage.ingest_data.ingest_data --data-to-manage ./data_to_manage.json --downloaded-manifest ./local.jsonl
   ```

4. After a successful ingestion, Polaris automatically combines compatible
   overlapping sources on the configured target grid. See the
   [combination guide](storage/README.md#automatic-combination) for coverage
   rules and how to retry this step independently.

Like the POLARIS you can access online or through a CLI, a local POLARIS will:
- Pre-compute coarser spatial and temporal resolutions to speed-up common queries like heatmaps, timeseries, and filter queries. 
- Ingest locally available data described by the downloaded-data manifest.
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
