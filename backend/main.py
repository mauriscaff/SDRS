from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Settings, get_settings
from .models import DatastoreCluster, OperationResult, Recommendation
from .sdrs import SDRSService
from .vcenter import VCenterSession

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

BASE_SETTINGS = get_settings()
API_PREFIX = BASE_SETTINGS.api_prefix


class ApplyRecommendationBody(BaseModel):
    confirmed: bool
    requested_by: str = Field(default="api", min_length=1, max_length=120)


class IgnoreRecommendationBody(BaseModel):
    requested_by: str = Field(default="api", min_length=1, max_length=120)
    reason: str | None = Field(default=None, max_length=1000)


def api_error(message: str, code: str, status_code: int) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error": message, "code": code})


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings: Settings = get_settings()
    vcenter_session = VCenterSession(settings)
    sdrs_service = SDRSService(settings=settings, vcenter_client=vcenter_session)

    app.state.settings = settings
    app.state.vcenter_session = vcenter_session
    app.state.sdrs_service = sdrs_service

    logger.info("Initializing VCenterSession during startup")
    if settings.has_vcenter_credentials:
        try:
            vcenter_session.ensure_connected()
            logger.info("vCenter startup connectivity check succeeded")
        except Exception as exc:
            logger.warning("vCenter startup connectivity check failed: %s", exc)
    else:
        logger.info("vCenter credentials not configured at startup")

    try:
        yield
    finally:
        vcenter_session.disconnect()


app = FastAPI(
    title="SDRS Manager",
    version="0.1.0",
    description="Storage DRS recommendation manager for vCenter 8.0.3",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # TODO: restrict origins in production.
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

FRONTEND_FILE = Path(__file__).resolve().parent.parent / "frontend" / "sdrs-manager.html"
if FRONTEND_FILE.exists():
    app.mount("/frontend", StaticFiles(directory=str(FRONTEND_FILE.parent)), name="frontend")


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail and "code" in detail:
        payload = {"error": str(detail["error"]), "code": str(detail["code"])}
    else:
        payload = {"error": str(detail), "code": "HTTP_ERROR"}
    return JSONResponse(status_code=exc.status_code, content=payload)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, __: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"error": "Request validation failed", "code": "VALIDATION_ERROR"},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_: Request, exc: Exception):
    logger.exception("Unhandled error", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error", "code": "INTERNAL_ERROR"},
    )


def _service(request: Request) -> SDRSService:
    return request.app.state.sdrs_service


def _session(request: Request) -> VCenterSession:
    return request.app.state.vcenter_session


@app.get(API_PREFIX + "/clusters", response_model=list[DatastoreCluster])
def get_clusters(request: Request) -> list[DatastoreCluster]:
    try:
        return _service(request).get_datastore_clusters()
    except PermissionError as exc:
        raise api_error(str(exc), "VCENTER_PERMISSION_DENIED", 403) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to list datastore clusters", exc_info=exc)
        raise api_error("Failed to list datastore clusters", "CLUSTERS_LIST_FAILED", 500) from exc


@app.get(API_PREFIX + "/clusters/{cluster_id}/recommendations", response_model=list[Recommendation])
def get_cluster_recommendations(request: Request, cluster_id: str) -> list[Recommendation]:
    try:
        return _service(request).get_recommendations(cluster_id)
    except PermissionError as exc:
        raise api_error(str(exc), "VCENTER_PERMISSION_DENIED", 403) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to list recommendations for cluster_id=%s", cluster_id, exc_info=exc)
        raise api_error("Failed to list recommendations", "RECOMMENDATIONS_LIST_FAILED", 500) from exc


@app.post(API_PREFIX + "/recommendations/{rec_key}/apply", response_model=OperationResult)
def apply_recommendation(request: Request, rec_key: str, body: ApplyRecommendationBody) -> OperationResult:
    if not body.confirmed:
        raise api_error(
            "Action requires explicit confirmation: set confirmed=true",
            "CONFIRMATION_REQUIRED",
            400,
        )

    try:
        return _service(request).apply_recommendation(
            key=rec_key,
            requested_by=body.requested_by,
            confirm=body.confirmed,
        )
    except KeyError as exc:
        raise api_error("Recommendation not found", "RECOMMENDATION_NOT_FOUND", 404) from exc
    except PermissionError as exc:
        raise api_error(str(exc), "VCENTER_PERMISSION_DENIED", 403) from exc
    except ValueError as exc:
        raise api_error(str(exc), "INVALID_REQUEST", 400) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to apply recommendation rec_key=%s", rec_key, exc_info=exc)
        raise api_error("Failed to apply recommendation", "APPLY_RECOMMENDATION_FAILED", 500) from exc


@app.post(API_PREFIX + "/recommendations/{rec_key}/ignore", response_model=OperationResult)
def ignore_recommendation(
    request: Request,
    rec_key: str,
    body: IgnoreRecommendationBody | None = None,
) -> OperationResult:
    payload = body or IgnoreRecommendationBody()

    try:
        return _service(request).ignore_recommendation(
            key=rec_key,
            requested_by=payload.requested_by,
            reason=payload.reason,
        )
    except KeyError as exc:
        raise api_error("Recommendation not found", "RECOMMENDATION_NOT_FOUND", 404) from exc
    except PermissionError as exc:
        raise api_error(str(exc), "VCENTER_PERMISSION_DENIED", 403) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to ignore recommendation rec_key=%s", rec_key, exc_info=exc)
        raise api_error("Failed to ignore recommendation", "IGNORE_RECOMMENDATION_FAILED", 500) from exc


@app.get(API_PREFIX + "/health")
def get_health(request: Request) -> dict[str, object]:
    connected = False
    pending_count = 0

    try:
        _session(request).ensure_connected()
        connected = True
    except Exception:
        connected = False

    if connected:
        try:
            clusters = _service(request).get_datastore_clusters()
            pending_count = sum(cluster.pending_recommendations for cluster in clusters)
        except Exception as exc:
            logger.warning("Unable to compute pending_count from clusters: %s", exc)

    return {
        "status": "ok",
        "vcenter_connected": connected,
        "pending_count": pending_count,
    }


@app.get("/")
def index():
    if FRONTEND_FILE.exists():
        return FileResponse(FRONTEND_FILE)
    raise api_error("Frontend not found", "FRONTEND_NOT_FOUND", 404)
