"""Capability contracts and explicit composition, without dynamic plugin loading."""

from collections.abc import Mapping
from typing import Protocol

from stoopwatch.domain import CapabilityDefinition, Job, Principal, Scope, StoopwatchError


class Capability(Protocol):
    definition: CapabilityDefinition

    async def run(self, job: Job) -> tuple[dict, dict[str, str]]: ...

    async def authorize_artifacts(self, scope: Scope, principal: Principal, artifacts: dict) -> None: ...

    def export(self, run: dict) -> dict: ...


class Capabilities:
    def __init__(self, workflows: Mapping[str, Capability]):
        self.workflows = dict(workflows)
        if any(name != workflow.definition.name for name, workflow in self.workflows.items()):
            raise ValueError("Capability names must match their definitions")
        self.definitions = {name: workflow.definition for name, workflow in self.workflows.items()}

    def require(self, name: str) -> Capability:
        try:
            return self.workflows[name]
        except KeyError:
            raise StoopwatchError("invalid_request", "Unknown capability") from None

    async def run(self, job: Job) -> tuple[dict, dict[str, str]]:
        return await self.require(job.capability).run(job)

    async def authorize_artifacts(self, scope: Scope, principal: Principal, run: dict) -> None:
        await self.require(run["capability"]).authorize_artifacts(scope, principal, run["artifacts"])

    def export(self, run: dict) -> dict:
        return self.require(run["capability"]).export(run)
