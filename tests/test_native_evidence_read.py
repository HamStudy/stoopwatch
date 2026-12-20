"""Saved native state uses the real workflow's artifact authorization boundary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from asgi_lifespan import LifespanManager
from test_native_seer import NATIVE, PRINCIPAL, REPORT, SCOPE, post, service

from stoopwatch.capabilities import Capabilities
from stoopwatch.capabilities.hunch.workflow import Workflow
from stoopwatch.domain import StoopwatchError
from stoopwatch.server import create_app


async def test_native_saved_report_rechecks_actual_artifacts_and_preserves_event_identity():
    services = service()
    services.configuration.catalog = None
    services.configuration.project.return_value = SimpleNamespace(repositories=[], use_linked_repositories=True)
    services.bridge.call = AsyncMock(return_value={"repositories": [{"repository_id": 1}]})
    repository = {"repository_id": 1, "provider": "gitlab", "external_id": "fixture:1",
                  "full_name": "team/project", "integration_id": 2}
    services.bridge.repository = AsyncMock(return_value=repository)
    services.bridge.authorize_evidence_projects = AsyncMock()
    services.workflow = Capabilities({"hunch": Workflow(None, None, services.bridge, None, services.activity,
                                                      configuration=services.configuration)})
    services.store.read.return_value = {
        "id": 1, "capability": "hunch", "scope": SCOPE.model_dump(), "revision": 4, "status": "completed", "owner_user_id": 73,
        "current_stage": "investigate", "completed_stage": "investigate", "updated_at": "2026-12-19T00:00:00Z",
        "commands": [], "artifacts": {"investigate": {"report": REPORT, "repositories": [repository], "evidence_project_ids": [59, 60],
            "context": {"event_id": "a" * 32}, "brief": {"content": "markdown"}}},
    }
    app = create_app(None, services=services)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        response = await post(client, "explorer/state", {"organization_id": 41, "run_id": 1})
        assert response.status_code == 200
        hunch = response.json()["session"]["metadata"]["hunch"]
        assert hunch["event_id"] == "a" * 32
        assert hunch["report"] == REPORT
        services.bridge.repository.assert_awaited_once_with(SCOPE, PRINCIPAL, 1)
        services.bridge.authorize_evidence_projects.assert_awaited_once_with(SCOPE, PRINCIPAL, {59, 60})
        services.bridge.authorize_evidence_projects.side_effect = StoopwatchError("forbidden", "Trace project access revoked")
        response = await post(client, "explorer/state", {"organization_id": 41, "run_id": 1})
        assert response.status_code == 403
        response = await post(client, "explorer/brief", {**SCOPE.model_dump(), "run_id": 1, "sentry_run_id": NATIVE["run_uuid"]})
        assert response.status_code == 403
        services.bridge.authorize_evidence_projects.side_effect = None
        services.bridge.call.return_value = {"repositories": []}
        response = await post(client, "explorer/state", {"organization_id": 41, "run_id": 1})
        assert response.status_code == 403
