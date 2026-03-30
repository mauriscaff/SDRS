from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field


class DatastoreMember(BaseModel):
    name: str
    capacity_gb: float | None = None
    free_gb: float | None = None
    usage_pct: float | None = None


class DatastoreCluster(BaseModel):
    id: str
    name: str
    sdrs_mode: Literal["automatico", "manual", "off"] = "off"
    sdrs_enabled: bool = False
    datastores: list[DatastoreMember] = Field(default_factory=list)

    pending_recommendations: int = 0
    total_capacity_gb: float | None = None
    free_space_gb: float | None = None
    latency_ms: float | None = None


class Recommendation(BaseModel):
    key: str
    cluster_id: str

    vm_name: str | None = None
    source_datastore: str | None = None
    target_datastore: str | None = None

    reason: str | None = None
    reason_type: Literal["space", "io", "other"] = "other"
    priority: Literal["alta", "media", "baixa"] = "media"
    migration_size_gb: float | None = None

    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ApplyRecommendationRequest(BaseModel):
    confirm: bool = Field(default=False)
    requested_by: str = Field(min_length=1, max_length=120)


class IgnoreRecommendationRequest(BaseModel):
    requested_by: str = Field(min_length=1, max_length=120)
    reason: str | None = Field(default=None, max_length=1000)


class OperationResult(BaseModel):
    key: str
    action: str
    status: str
    message: str
    requested_by: str
    task_result: str | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class HealthResponse(BaseModel):
    total_clusters: int
    pending_recommendations: int
    avg_latency_ms: float | None
    used_space_percent: float | None
    last_updated: datetime
