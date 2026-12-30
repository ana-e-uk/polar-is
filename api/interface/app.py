"""HTTP interface for querying data managed by Polar-is."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import os
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from polaris.config import PROJECT_ROOT, Settings, get_settings
from polaris.services.job_service import (
    JobAccessDenied,
    JobNotFound,
    JobQueueFull,
    job_service,
)
from polaris.services.cleanup import cleanup_stale_outputs
from polaris.services.query_log import log_rejected_request
from polaris.services.result_serializer import (
    grid_mapping as _grid_mapping,
)
from storage.hierarchy import calendar_units
from storage.ingest_data.publication import store_snapshot
from storage.query_data.layout import _load_grid
from storage.catalog_store import open_catalog
from storage.query_data.query_data import TIME_UNITS, available_combined_variants, normalize_query


class RegionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    west: float
    east: float
    south: float
    north: float


class QueryRequest(BaseModel):
    """Browser-facing form of a Polar-is query."""

    model_config = ConfigDict(extra="forbid")

    variable: str
    region: RegionRequest
    time_start: str
    time_end: str
    coarseness_factor: int
    time_unit: str
    function: str
    aggregation_method: str
    repository: str | None = None
    dataset: str | None = None
    additional_parameters: dict[str, Any] = Field(default_factory=dict)
    predicate: str | None = None
    filter_value: float | None = None


class DownloadDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_id: str
    decision: str


class JobRequest(BaseModel):
    """One asynchronous query and its desired artifacts."""

    model_config = ConfigDict(extra="forbid")

    query: QueryRequest
    outputs: list[str] = Field(min_length=1)
    local_only: bool = False


@dataclass(frozen=True)
class ApiIdentity:
    owner: str
    enforce_owner_limit: bool


def access_mode() -> str:
    raw_mode = os.getenv("POLARIS_ACCESS_MODE")
    if raw_mode is None or not raw_mode.strip():
        raise RuntimeError(
            "POLARIS_ACCESS_MODE must be set to 'anonymous' or 'token'"
        )
    mode = raw_mode.strip().lower()
    if mode not in {"anonymous", "token"}:
        raise RuntimeError(
            "POLARIS_ACCESS_MODE must be either 'anonymous' or 'token'"
        )
    return mode


def configured_tokens(*, required: bool) -> dict[str, str]:
    raw_tokens = os.getenv("POLARIS_API_TOKENS", "")
    if not raw_tokens:
        if required:
            raise RuntimeError(
                "POLARIS_ACCESS_MODE=token requires POLARIS_API_TOKENS"
            )
        return {}
    try:
        tokens = json.loads(raw_tokens)
    except json.JSONDecodeError as error:
        raise RuntimeError("POLARIS_API_TOKENS is not valid JSON") from error
    if not isinstance(tokens, dict) or not tokens:
        raise RuntimeError("POLARIS_API_TOKENS must be a non-empty JSON object")
    if not all(
        isinstance(token, str)
        and token
        and isinstance(owner, str)
        and owner
        for token, owner in tokens.items()
    ):
        raise RuntimeError(
            "POLARIS_API_TOKENS must map non-empty token strings to owner names"
        )
    return tokens


def validate_access_configuration() -> str:
    mode = access_mode()
    if mode == "token":
        configured_tokens(required=True)
    return mode


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_access_configuration()
    cleanup_stale_outputs(honor_active_markers=False)
    yield


def api_settings() -> Settings:
    """Dependency boundary used by tests and future deployments."""
    return get_settings()


def _availability(settings: Settings) -> list[dict[str, Any]]:
    """Summarize dataset envelopes from the shared catalogs and index."""
    with open_catalog(settings) as catalog:
        datasets = {r["dataset_variant_id"]: r for r in catalog.datasets()}
        envelopes = list(catalog.envelopes())
    grid_bounds: dict[tuple, dict[str, float]] = {}
    grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for record in envelopes:
        dataset = datasets.get(record["dataset_variant_id"])
        if dataset is None:
            continue
        grid_id = record["grid_id"]
        window = (grid_id, record["grid_y_start"], record["grid_y_stop"],
                  record["grid_x_start"], record["grid_x_stop"])
        if window not in grid_bounds:
            grid_path = settings.grids_dir / f"{grid_id}.nc"
            if not grid_path.is_file():
                continue
            grid = _load_grid(grid_path).isel(
                y=slice(window[1], window[2]), x=slice(window[3], window[4])
            )
            latitude = grid.latitude.values
            # Convert before taking the envelope so -0.25 to 0.25 stays local.
            longitude = (grid.longitude.values + 180) % 360 - 180
            grid_bounds[window] = {
                "west": float(longitude.min()),
                "east": float(longitude.max()),
                "south": float(latitude.min()),
                "north": float(latitude.max()),
            }
        bounds = grid_bounds[window]
        parameters = dataset.get("additional_parameters") or {}
        variable_metadata = dataset.get("variables", {}).get(record["variable"], {})
        source_resolution = variable_metadata.get("source_temporal_resolution")
        definition = settings.name_docs.get(dataset["repository"], {}).get(
            dataset["dataset"], {}
        )
        spatial_resolution = (definition.get("grid") or {}).get("resolution")
        if isinstance(spatial_resolution, list) and len(spatial_resolution) == 1:
            spatial_resolution = spatial_resolution[0]
        key = (
            dataset["repository"],
            dataset["dataset"],
            record["variable"],
            json.dumps(parameters, sort_keys=True, separators=(",", ":")),
        )
        row = grouped.setdefault(
            key,
            {
                "repository": key[0],
                "dataset": key[1],
                "variable": key[2],
                "additional_parameters": parameters,
                "region": dict(bounds),
                "time_start": record["time_start"],
                "time_end": record["time_end"],
                "spatial_resolutions": set(),
                "temporal_resolutions": set(),
            },
        )
        row["region"]["west"] = min(row["region"]["west"], bounds["west"])
        row["region"]["east"] = max(row["region"]["east"], bounds["east"])
        row["region"]["south"] = min(row["region"]["south"], bounds["south"])
        row["region"]["north"] = max(row["region"]["north"], bounds["north"])
        row["time_start"] = min(row["time_start"], record["time_start"])
        row["time_end"] = max(row["time_end"], record["time_end"])
        if spatial_resolution is not None:
            row["spatial_resolutions"].add(spatial_resolution)
        if source_resolution is not None:
            row["temporal_resolutions"].add(source_resolution)

    rows = []
    for row in grouped.values():
        west, east = row["region"]["west"], row["region"]["east"]
        if east - west >= 359:
            west, east = -180.0, 180.0
        row["region"]["west"] = round(west, 3)
        row["region"]["east"] = round(east, 3)
        row["region"]["south"] = round(row["region"]["south"], 3)
        row["region"]["north"] = round(row["region"]["north"], 3)
        row["spatial_resolutions"] = sorted(
            value for value in row["spatial_resolutions"] if value is not None
        )
        row["temporal_resolutions"] = sorted(
            value for value in row["temporal_resolutions"] if value is not None
        )
        rows.append(row)
    return sorted(
        rows,
        key=lambda row: (
            row["repository"],
            row["dataset"],
            row["variable"],
            json.dumps(row["additional_parameters"], sort_keys=True),
        ),
    )


def _catalog(settings: Settings) -> dict[str, Any]:
    repository_titles = settings.frontend_titles.get("repository", {})
    available_products: dict[tuple[str, str], set[tuple[str, str, int]]] = {}
    combined = settings.combined_dataset
    combined_key = (combined.get("repository"), combined.get("dataset"))
    with open_catalog(settings) as catalog:
        for repo, dataset, variable, time, factor in catalog.available_levels():
            available_products.setdefault((repo, dataset), set()).add((variable, time, factor))
    repositories = []
    for repository_name, dataset_definitions in settings.name_docs.items():
        datasets = []
        for dataset_name, definition in dataset_definitions.items():
            sampling = definition.get("temporal_sampling", [])
            units = (*calendar_units(sampling[0], include_native=True), "Source") if sampling else TIME_UNITS
            datasets.append(
                {
                    "name": dataset_name,
                    "display_name": definition.get("display_name"),
                    "variables": sorted(set(definition.get("variables", {}).values())),
                    "additional_parameters": definition.get(
                        "additional_parameters", {}
                    ),
                    "temporal_sampling": sampling,
                    "time_units": list(units),
                    "grid": definition.get("grid"),
                    "available_products": [
                        {
                            "variable": variable,
                            "time_unit": time_unit,
                            "coarseness_factor": factor,
                        }
                        for variable, time_unit, factor in sorted(
                            available_products.get(
                                (repository_name, dataset_name), set()
                            )
                        )
                    ],
                }
            )
            if (repository_name, dataset_name) == combined_key:
                datasets[-1]["variants_by_variable"] = available_combined_variants(settings)
        repositories.append(
            {
                "name": repository_name,
                "display_name": repository_titles.get(repository_name),
                "datasets": datasets,
            }
        )
    return {
        "repositories": repositories,
        "frontend_titles": settings.frontend_titles,
        "coarseness_factors": sorted(settings.supported_coarseness_factors),
        "time_units": list(TIME_UNITS),
        "functions": list(settings.supported_query_functions),
        "aggregation_methods": list(settings.function_aggregation_methods),
    }


app = FastAPI(
    title="Polar-is API",
    description="Query the spatio-temporal data managed by Polar-is.",
    version="0.1.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Content-Type", "Authorization", "X-Polaris-Client"],
)

_bearer = HTTPBearer(auto_error=False)


def api_identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> ApiIdentity:
    """Return an anonymous conference identity or a configured token owner."""
    if access_mode() == "anonymous":
        return ApiIdentity("anonymous", enforce_owner_limit=False)
    try:
        tokens = configured_tokens(required=True)
    except RuntimeError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    if credentials is None or credentials.credentials not in tokens:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid Polar-is access token is required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return ApiIdentity(tokens[credentials.credentials], enforce_owner_limit=True)


@app.get("/api/catalog")
def get_catalog(settings: Settings = Depends(api_settings)) -> dict[str, Any]:
    with store_snapshot(settings):
        return _catalog(settings)


@app.get("/api/availability")
def get_availability(
    settings: Settings = Depends(api_settings),
) -> dict[str, Any]:
    with store_snapshot(settings):
        return {"rows": _availability(settings)}


def job_request_context(
    request: Request,
    identity: ApiIdentity = Depends(api_identity),
    settings: Settings = Depends(api_settings),
) -> ApiIdentity:
    """Keep the authenticated owner for submissions rejected before job creation."""
    request.state.query_context = settings, identity.owner
    return identity


@app.exception_handler(RequestValidationError)
async def rejected_query(request: Request, error: RequestValidationError):
    """Record malformed query fields without logging credentials or unrelated requests."""
    context = getattr(request.state, "query_context", None)
    if context:
        settings, owner = context
        body = error.body if isinstance(error.body, dict) else {}
        raw = body.get("query")
        query = {k: v for k, v in raw.items() if k in QueryRequest.model_fields} if isinstance(raw, dict) else {}
        local_only = request.url.path.endswith("/matches") or body.get("local_only") is True
        log_rejected_request(settings, dict(query=query, outputs=body.get("outputs"), local_only=local_only),
                             owner=owner, client=request.headers.get("X-Polaris-Client"))
    return await request_validation_exception_handler(request, error)


@app.post("/api/v1/matches")
def matching_datasets(
    request: JobRequest,
    identity: ApiIdentity = Depends(job_request_context),
    settings: Settings = Depends(api_settings),
    x_polaris_client: str | None = Header(default=None),
) -> list[dict[str, Any]]:
    """Expand an optional dataset into local variants for the ordinary query planner."""
    def log_unmatched():
        log_rejected_request(settings, dict(request.model_dump(), local_only=True),
                             owner=identity.owner, client=x_polaris_client or "api")

    try:
        query = normalize_query(request.query.model_dump(), settings, discovery=True)
    except ValueError as error:
        log_unmatched()
        raise HTTPException(status_code=422, detail=str(error)) from error
    with store_snapshot(settings), open_catalog(settings) as catalog:
        fields = catalog.variables(variable=query.variable, dataset=query.dataset)
    matches = [
        {key: field[key] for key in ("repository", "dataset", "additional_parameters")}
        for field in fields
        if (not query.repository or field["repository"] == query.repository)
        and query.additional_parameters.items() <= field["additional_parameters"].items()
        and (query.time_unit == "Source" or query.time_unit in calendar_units(
            field["temporal_resolution"], include_native=True
        ))
    ]
    # Each matching job is logged separately by the queue.
    if not matches:
        log_unmatched()
    return matches


@app.post("/api/v1/jobs", status_code=status.HTTP_202_ACCEPTED)
def create_job(
    request: JobRequest,
    identity: ApiIdentity = Depends(job_request_context),
    settings: Settings = Depends(api_settings),
    x_polaris_client: str | None = Header(default=None),
) -> dict[str, Any]:
    """Validate and enqueue one prototype query job."""
    try:
        job = job_service.submit(
            request.query.model_dump(),
            request.outputs,
            identity.owner,
            settings,
            enforce_owner_limit=identity.enforce_owner_limit,
            client=x_polaris_client or "api",
            local_only=request.local_only,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except JobQueueFull as error:
        raise HTTPException(
            status_code=429,
            detail=str(error),
            headers={"Retry-After": "5"},
        ) from error
    return job_service.response(job)


def _owned_job(job_id: str, owner: str):
    try:
        return job_service.get(job_id, owner)
    except JobAccessDenied as error:
        raise HTTPException(status_code=403, detail="Job access denied") from error
    except JobNotFound as error:
        raise HTTPException(status_code=404, detail="Job not found") from error


@app.get("/api/v1/jobs/{job_id}")
def get_job(
    job_id: str,
    identity: ApiIdentity = Depends(api_identity),
) -> dict[str, Any]:
    return job_service.response(_owned_job(job_id, identity.owner))


@app.post("/api/v1/jobs/{job_id}/decision", status_code=202)
def decide_download(
    job_id: str,
    request: DownloadDecision,
    identity: ApiIdentity = Depends(api_identity),
    settings: Settings = Depends(api_settings),
):
    """Bind approval to the exact proposal shown to the job owner."""
    _owned_job(job_id, identity.owner)
    try:
        job = job_service.decide(job_id, identity.owner, request.proposal_id,
                                 request.decision, settings)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return job_service.response(job)


@app.delete("/api/v1/jobs/{job_id}")
def cancel_job(
    job_id: str,
    identity: ApiIdentity = Depends(api_identity),
) -> dict[str, Any]:
    _owned_job(job_id, identity.owner)
    return job_service.response(job_service.cancel(job_id, identity.owner))


@app.get("/api/v1/jobs/{job_id}/outputs/{group_id}/{kind}")
def download_job_output(
    job_id: str,
    group_id: str,
    kind: str,
    identity: ApiIdentity = Depends(api_identity),
) -> FileResponse:
    _owned_job(job_id, identity.owner)
    try:
        artifact = job_service.artifact(job_id, group_id, kind, identity.owner)
    except JobNotFound as error:
        raise HTTPException(status_code=404, detail="Job output not found") from error
    if not artifact.path.is_file():
        raise HTTPException(status_code=404, detail="Job output not found")
    return FileResponse(
        artifact.path,
        media_type=artifact.media_type,
        filename=artifact.filename,
    )


@app.get("/api/v1/status")
def get_service_status() -> dict[str, Any]:
    return {"access_mode": access_mode(), **job_service.status()}


frontend_dist = PROJECT_ROOT / "api" / "interface" / "frontend" / "dist"
if frontend_dist.is_dir():
    app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")
