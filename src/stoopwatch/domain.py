"""Shared application values; neither Sentry nor an agent SDK owns the run state."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Scope(StrictModel):
    organization_id: StrictInt = Field(gt=0)
    project_id: StrictInt = Field(gt=0)
    group_id: StrictInt = Field(gt=0)


class Actor(StrictModel):
    type: str
    id: StrictInt | None = None
    delegated_user_id: StrictInt | None = None

    @property
    def user_id(self) -> int:
        value = self.id if self.type == "user" else self.delegated_user_id
        if self.type == "service_account" or value is None or value <= 0:
            raise StoopwatchError("forbidden", "An initiating Sentry user is required")
        return value


class Principal(StrictModel):
    actor: Actor
    organization_id: StrictInt
    project_id: StrictInt | None = None

    def assert_scope(self, scope: Scope) -> None:
        _ = self.actor.user_id
        if self.organization_id != scope.organization_id or (
            self.project_id is not None and self.project_id != scope.project_id
        ):
            raise StoopwatchError("forbidden", "The requested scope does not match the caller")


@dataclass(frozen=True)
class CapabilityDefinition:
    """A capability declares its stages; the queue enforces them atomically."""

    name: str
    initial_stage: str
    transitions: dict[str, set[str]]
    invalidates: dict[str, set[str]] = field(default_factory=dict)

    @property
    def stages(self) -> set[str]:
        return {self.initial_stage, *self.transitions, *(stage for values in self.transitions.values() for stage in values)}


class StageRequest(StrictModel):
    request_id: UUID
    scope: Scope
    capability: str = Field(min_length=1)
    stage: str = Field(min_length=1)
    run_id: StrictInt | None = Field(default=None, gt=0)
    instruction: str | None = None
    expected_revision: StrictInt | None = Field(default=None, ge=0)


@dataclass(frozen=True)
class Accepted:
    run_id: int
    command_id: UUID
    revision: int


@dataclass(frozen=True)
class Job:
    command_id: UUID
    run_id: int
    scope: Scope
    principal: Principal
    capability: str
    stage: str
    owner: str
    revision: int
    instruction: str | None
    payload: dict[str, Any] = field(default_factory=dict)
    checkpoint: dict[str, str] | None = None
    created_at: datetime | None = None


class StoopwatchError(Exception):
    """Only explicitly safe messages may be exposed to operators or the UI."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.safe_message = message
