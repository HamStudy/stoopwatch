"""The read-only bridge never dispatches provider mutations or obsolete operations."""

import json

import httpx
import pytest

from stoopwatch.domain import Actor, Principal, Scope, StoopwatchError
from stoopwatch.sentry import SentryBridge

SCOPE = Scope(organization_id=41, project_id=59, group_id=71)
PRINCIPAL = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)


@pytest.mark.parametrize("operation", ["authorize_publish", "publish", "push", "http"])
async def test_unknown_bridge_operation_is_rejected_without_network(operation):
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: calls.append(request))) as client:
        bridge = SentryBridge("https://sentry.test", "test-secret" * 4, "test-scm-secret" * 4, client)
        with pytest.raises(StoopwatchError) as caught:
            await bridge.call(SCOPE, PRINCIPAL, operation)
    assert caught.value.kind == "invalid_request"
    assert calls == []


@pytest.mark.parametrize("action", [{"method": method} for method in ["POST", "PUT", "PATCH", "DELETE", "get"]] + [{}])
async def test_provider_mutations_are_refused_before_any_request(action):
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: calls.append(request))) as client:
        bridge = SentryBridge("https://sentry.test", "test-secret" * 4, "test-scm-secret" * 4, client)
        with pytest.raises(StoopwatchError, match="read-only"):
            await bridge.scm(SCOPE, PRINCIPAL, 90, action)
    assert calls == []


async def test_read_rpc_rechecks_repository_and_preserves_get_action():
    calls = []
    def respond(request):
        calls.append(request)
        if request.url.path.endswith("/bridge/"):
            assert json.loads(request.content) == {"operation": "repository", "repository_id": 90}
            return httpx.Response(200, json={"repository_id": 90})
        assert request.method == "POST"  # The native RPC carries a read-only provider action.
        assert json.loads(request.content) == {"type": "action", "data": {"method": "GET", "path": "/projects/90"}}
        return httpx.Response(200, json={"default_branch": "main"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bridge = SentryBridge("https://sentry.test", "test-secret" * 4, "test-scm-secret" * 4, client)
        assert await bridge.scm(SCOPE, PRINCIPAL, 90, {"method": "GET", "path": "/projects/90"}) == {"default_branch": "main"}
    assert len(calls) == 2


@pytest.mark.parametrize("status,kind", [(404, "not_found"), (403, "forbidden"), (502, "sentry_unavailable")])
async def test_evidence_http_failures_have_known_safe_outcomes(status, kind):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status, text="private body"))) as client:
        bridge = SentryBridge("https://sentry.test", "test-secret" * 4, "test-scm-secret" * 4, client)
        with pytest.raises(StoopwatchError) as caught:
            await bridge.call(SCOPE, PRINCIPAL, "issue")
    assert caught.value.kind == kind
    assert caught.value.details == {"http_status": status}
    assert "private body" not in caught.value.safe_message
