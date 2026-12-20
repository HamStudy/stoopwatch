"""Native read-only evidence: scoped identity, explicit gaps, and immutable provenance."""

import ast
import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest
from test_sentry_bridge import PRINCIPAL, SCOPE

from stoopwatch.auth import verify_viewer
from stoopwatch.domain import StoopwatchError
from stoopwatch.evidence import (
    EVIDENCE_METHODS,
    SentryEvidence,
    event_identity,
    trace_projects,
)
from stoopwatch.sentry import SentryBridge, encoded

TRACE = "a" * 32


async def test_evidence_uses_stock_viewer_authenticated_rpc_and_rechecks_job_access():
    calls = []
    data = {"project_id": SCOPE.project_id, "owners": []}

    def respond(request):
        calls.append(request)
        assert verify_viewer(request.headers["X-Viewer-Context"], ["viewer-secret" * 4]) == PRINCIPAL
        if request.url.path.endswith("/bridge/"):
            assert json.loads(request.content) == {"operation": "authorize"}
            return httpx.Response(200, json={"scope": SCOPE.model_dump()})
        assert request.url.path == "/api/0/organizations/41/seer-rpc/get_issue_ownership/"
        assert json.loads(request.content) == {"args": {"issue_id": "71"}}
        assert "Authorization" not in request.headers
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bridge = SentryBridge("https://sentry.test", "viewer-secret" * 4, "unused-scm", client, rpc_secret="unused-rpc")
        reader = SentryEvidence(bridge, SCOPE, PRINCIPAL, {})
        result = await reader.read("get_issue_ownership", {})
    digest = hashlib.sha256(encoded(data)).hexdigest()
    assert result["source_id"] == "sentry:get_issue_ownership:" + digest
    assert result["data"] == data
    assert result["provenance"]["sha256"] == digest
    assert len(calls) == 2


class Bridge:
    def __init__(self, result=None):
        self.calls, self.result = [], result

    async def authorize(self, scope, principal):
        principal.assert_scope(scope)
        self.calls.append("authorize")

    async def evidence_rpc(self, scope, principal, operation, arguments):
        self.calls.append((operation, arguments))
        return self.result

    async def authorize_evidence_projects(self, scope, principal, projects):
        self.calls.append(("authorize_projects", sorted(projects)))

    async def call(self, scope, principal, operation):
        assert operation == "issue"
        return {"project_slug": "current-project"}


@pytest.mark.parametrize("operation,args", [
    ("assign_issue", {}), ("get_issue_ownership", {"issue_id": "999"}),
    ("get_issue_committers", {"organization_id": 999}),
    ("get_trace_waterfall", {"project_ids": [999]}),
    ("get_log_attributes_for_trace", {"query": "arbitrary"}),
    ("get_log_attributes_for_trace", {"project_slugs": ["foreign"]}),
    ("get_project_members", {"project_id": 999}),
])
async def test_unknown_operations_and_identity_overrides_never_reach_sentry(operation, args):
    bridge = Bridge()
    with pytest.raises(StoopwatchError):
        await SentryEvidence(bridge, SCOPE, PRINCIPAL, {}).read(operation, args)
    assert bridge.calls == []


async def test_trace_defaults_are_taken_from_collected_event_and_no_local_log_limit_is_imposed():
    bridge = Bridge({"data": []})
    reader = SentryEvidence(bridge, SCOPE, PRINCIPAL, {"contexts": {"trace": {"trace_id": TRACE}}})
    await reader.read("get_log_attributes_for_trace", {"trace_id": None, "limit": None})
    assert bridge.calls == ["authorize", ("get_log_attributes_for_trace", {
        "trace_id": TRACE, "limit": None, "project_slugs": ["current-project"]}), ("authorize_projects", [59])]


@pytest.mark.parametrize("event", [None, {}, {"contexts": {"trace": {"trace_id": "not-an-id"}}}])
async def test_missing_trace_identity_is_a_clear_tool_failure(event):
    bridge = Bridge({})
    with pytest.raises(StoopwatchError, match="Supply a full trace ID"):
        await SentryEvidence(bridge, SCOPE, PRINCIPAL, event).read("get_trace_waterfall", {})
    assert bridge.calls == []


@pytest.mark.parametrize("data,kind", [(None, "not_found"), ({"project_id": 999}, "forbidden")])
async def test_unavailable_or_cross_project_issue_evidence_is_not_accepted(data, kind):
    with pytest.raises(StoopwatchError) as caught:
        await SentryEvidence(Bridge(data), SCOPE, PRINCIPAL, {}).read("get_issue_ownership", {})
    assert caught.value.kind == kind


def test_event_identity_is_derived_and_validated_from_collected_event():
    assert event_identity(None, SCOPE) is None
    assert event_identity({"eventID": "not-an-id"}, SCOPE) is None
    assert event_identity({"eventID": "A" * 32, "groupID": "71", "projectID": "59"}, SCOPE) == TRACE
    with pytest.raises(StoopwatchError):
        event_identity({"eventID": TRACE, "groupID": "999"}, SCOPE)


def test_all_evidence_operations_are_stock_public_read_only_methods_with_native_scope_filter():
    source = os.getenv("STOOPWATCH_SENTRY_SOURCE")
    if not source:
        pytest.skip("Set STOOPWATCH_SENTRY_SOURCE to pristine pinned Sentry")
    tree = ast.parse((Path(source) / "src/sentry/seer/endpoints/organization_seer_rpc.py").read_text())
    registry = next(node.value for node in tree.body if isinstance(node, ast.AnnAssign)
                    and node.target.id == "public_org_seer_method_registry")
    assert EVIDENCE_METHODS <= {key.value for key in registry.keys}
    project_registry = next(node.value for node in tree.body if isinstance(node, ast.AnnAssign)
                            and node.target.id == "public_project_seer_method_registry")
    assert {"get_project_members"} <= {key.value for key in project_registry.keys}
    native = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "OrganizationSeerRpcEndpoint")
    dispatch = next(node for node in native.body if isinstance(node, ast.FunctionDef) and node.name == "_dispatch_to_local_method")
    text = ast.unparse(dispatch)
    assert "bind_public_seer_caller(request.access)" in text
    assert "_filter_issue_scoped_result" in text


def test_nested_trace_dependencies_include_children_errors_occurrences_and_uptime():
    trace = {"trace": [{"project_id": 59, "event_type": "span", "children": [
        {"project_id": 60, "event_type": "uptime_check", "children": [{"project_id": 61}],
         "errors": [{"project_id": 62}], "occurrences": [{"project_id": 63}]}]}]}
    assert trace_projects(trace) == {59, 60, 61, 62, 63}
    with pytest.raises(StoopwatchError, match="project identity"):
        trace_projects({"trace": [{"project_id": 59, "children": [{"description": "private"}]}]})


async def test_full_trace_is_retained_and_all_touched_projects_become_authorization_dependencies():
    data = {"trace": [{"project_id": 59, "children": [{"project_id": 60, "errors": [{"project_id": 61}]}]}]}
    bridge = Bridge(data)
    reader = SentryEvidence(bridge, SCOPE, PRINCIPAL, {})
    result = await reader.read("get_trace_waterfall", {"trace_id": TRACE})
    assert result["data"] == data
    assert result["provenance"]["project_ids"] == [59, 60, 61]
    assert reader.project_ids == {59, 60, 61}
    assert bridge.calls[-1] == ("authorize_projects", [59, 60, 61])


@pytest.mark.parametrize("project_id", [None, 60, "59", True])
async def test_logs_cannot_escape_project_scope_through_a_renamed_slug_or_missing_identity(project_id):
    data = {"data": [{"attributes": {"project.id": {"value": project_id}}}]}
    with pytest.raises(StoopwatchError, match="selected project"):
        await SentryEvidence(Bridge(data), SCOPE, PRINCIPAL, {}).read("get_log_attributes_for_trace", {"trace_id": TRACE})


async def test_saved_project_authorization_uses_native_project_scoped_rpc():
    calls = []
    def respond(request):
        calls.append(request)
        assert verify_viewer(request.headers["X-Viewer-Context"], ["viewer-secret" * 4]) == PRINCIPAL
        assert request.url.path == "/api/0/organizations/41/seer-rpc/get_project_members/"
        assert json.loads(request.content) == {"args": {"project_id": 60, "limit": 1}}
        return httpx.Response(403, json={"detail": "Private membership details"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bridge = SentryBridge("https://sentry.test", "viewer-secret" * 4, "unused", client, rpc_secret="unused")
        with pytest.raises(StoopwatchError, match="Sentry refused"):
            await bridge.authorize_evidence_projects(SCOPE, PRINCIPAL, [59, 60])
    assert len(calls) == 1
