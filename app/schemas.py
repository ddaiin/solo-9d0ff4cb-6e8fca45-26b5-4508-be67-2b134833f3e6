"""Pydantic request/response models."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Status = Literal["fault", "recover"]


class ServiceIn(BaseModel):
    name: str = Field(..., min_length=1, description="Unique service name")
    dependencies: list[str] = Field(
        default_factory=list,
        description="Names of upstream services this service depends on",
    )


class GraphPayload(BaseModel):
    version: Optional[str] = Field(
        default=None, description="Optional caller-supplied graph version label"
    )
    services: list[ServiceIn] = Field(
        ..., min_length=1, description="Full dependency graph (whole-version replace)"
    )


class ReportPayload(BaseModel):
    service: str = Field(..., min_length=1)
    seq: int = Field(..., gt=0, description="Strictly positive, increasing per service")
    status: Status


class RootCause(BaseModel):
    service: str
    paths: list[list[str]]


class ActionableFault(BaseModel):
    service: str
    last_seq: int


class SuppressedFault(BaseModel):
    service: str
    last_seq: int
    root_causes: list[str]
    paths: list[list[str]]


class AlertsResponse(BaseModel):
    environment_id: str
    environment_name: str
    graph_revision: int
    graph_version: Optional[str]
    services: list[str]
    actionable_faults: list[ActionableFault]
    suppressed_faults: list[SuppressedFault]
    down_services: list[str]
    unreported_services: list[str]
    healthy_services: list[str]


class GraphResponse(BaseModel):
    environment_id: str
    environment_name: str
    revision: int
    version: Optional[str]
    committed_at: Optional[str]
    services: list[ServiceIn]


class ReportResponse(BaseModel):
    environment_id: str
    applied: bool
    duplicate: bool
    service: str
    seq: int
    status: Status
    current_status: Literal["up", "down"]
    last_seq: int


class ReplaceResponse(BaseModel):
    environment_id: str
    accepted: bool
    revision: int
    version: Optional[str]
    service_count: int
    edge_count: int
    preserved_state: list[str]


class EnvironmentCreate(BaseModel):
    name: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="Human-readable unique environment name",
    )


class EnvironmentCreated(BaseModel):
    id: str
    name: str
    created_at: str
    token: str = Field(
        ...,
        description=(
            "Access token, returned exactly once. Send it as the "
            "X-Environment-Token header on every subsequent request."
        ),
    )


class EnvironmentInfo(BaseModel):
    id: str
    name: str
    is_default: bool


class ResetResponse(BaseModel):
    reset: bool
    environment_id: str
    environment_name: str
