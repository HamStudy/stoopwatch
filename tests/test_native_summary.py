"""Native summary projection and authenticated Django requests; no model or Sentry server."""

import ast
import os
from pathlib import Path

import pytest
import test_shim
from django.test import Client, override_settings
from django.urls import clear_url_caches
from pydantic import BaseModel
from rest_framework.exceptions import NotFound
from stoopwatch_sentry.native_dispatch import NativeStateUnavailable
from stoopwatch_sentry.native_summary import build_summary_urlpatterns, issue_summary

host = test_shim.host
urlpatterns = build_summary_urlpatterns(host)
API = "/api/0/organizations/4512603652161536/issues/12/summarize/"


def saved_state():
    return {"autofix": {"run_id": 71, "status": "completed", "blocks": [{"artifacts": [{"key": "hunch", "data": {
        "scope": {"organization_id": 4512603652161536, "project_id": 4, "group_id": 12},
        "revision": 3, "report": {"summary": "The client retried a declined payment.",
            "diagnosis": "The resolver propagates the provider decline as an internal error.",
            "confidence": "likely", "status": "ready"},
    }}]}]}}


@pytest.fixture(autouse=True)
def boundary():
    host.reset()
    host.backend = saved_state()
    with override_settings(ROOT_URLCONF=__name__):
        clear_url_caches()
        yield
    clear_url_caches()


def test_saved_report_is_read_without_starting_a_model_or_claiming_event_analysis():
    host.run_write = False
    response = Client().post(API, {}, content_type="application/json")
    assert response.status_code == 200
    value = response.json()
    assert value["groupId"] == "12" and value["eventId"] == ""
    assert value["headline"] == "The client retried a declined payment."
    assert value["whatsWrong"].startswith("**Hunch investigation.**")
    assert value["possibleCause"].startswith("Diagnosis (likely):")
    assert value["trace"] is None and value["scores"] is None
    assert value["stoopwatch"]["ready"] is True
    assert value["stoopwatch"]["runId"] == 71
    assert host.calls == [("authorize",), ("native_state", 12)]
    assert response["Cache-Control"] == "private, no-store"


@pytest.mark.parametrize("state", [
    {"autofix": None},
    {"autofix": {"status": "processing", "blocks": []}},
    {"autofix": {"status": "error", "blocks": []}},
])
def test_no_saved_report_is_truthfully_empty_without_triggering_work(state):
    host.backend = state
    response = Client().post(API, {}, content_type="application/json")
    assert response.status_code == 200
    value = response.json()
    assert value["headline"] == ""
    assert value["whatsWrong"] is None and value["possibleCause"] is None
    assert value["stoopwatch"]["ready"] is False
    assert value["stoopwatch"]["reason"] == "not_ready"
    assert host.calls == [("authorize",), ("native_state", 12)]


def test_requested_event_is_not_falsely_bound_to_issue_report():
    response = Client().post(API, {"event_id": "a" * 32}, content_type="application/json")
    assert response.status_code == 200
    value = response.json()
    assert value["eventId"] == "" and value["headline"] == ""
    assert value["stoopwatch"]["reason"] == "event_not_available"
    assert not value["stoopwatch"]["ready"]


def test_specific_inspected_event_is_summarized_but_newer_event_is_never_relabelled():
    host.backend["autofix"]["blocks"][0]["artifacts"][0]["data"]["event_id"] = "a" * 32
    for requested in (None, "a" * 32, "A" * 32):
        body = {"event_id": requested} if requested else {}
        value = Client().post(API, body, content_type="application/json").json()
        assert value["eventId"] == "a" * 32
        assert value["stoopwatch"]["ready"]
        assert value["stoopwatch"]["scope"] == "event"
    value = Client().post(API, {"event_id": "b" * 32}, content_type="application/json").json()
    assert value["eventId"] == "" and value["headline"] == ""
    assert value["stoopwatch"]["reason"] == "event_not_available"


@pytest.mark.parametrize("identity", [12, "invalid", {"id": "a" * 32}])
def test_malformed_saved_event_identity_is_not_accepted(identity):
    host.backend["autofix"]["blocks"][0]["artifacts"][0]["data"]["event_id"] = identity
    assert Client().post(API, {}, content_type="application/json").status_code == 502


@pytest.mark.parametrize("access", ["access", "ai", "read"])
def test_revoked_access_and_ai_optout_are_enforced(access):
    setattr(host, access, False)
    response = Client().post(API, {}, content_type="application/json")
    assert response.status_code == 403
    assert not any(call[0] == "native_state" for call in host.calls)


def test_route_preserves_membership_csrf_and_org_boundary():
    assert Client().post(API, {}, content_type="application/json", HTTP_X_ANONYMOUS="1").status_code == 403
    assert Client(enforce_csrf_checks=True).post(API, {}, content_type="application/json").status_code == 403
    assert Client().post(API.replace("4512603652161536", "99"), {}, content_type="application/json").status_code == 404
    assert Client().get(API).status_code == 405


@pytest.mark.parametrize("body", [{"event_id": 1}, {"start": True}, []])
def test_bad_summary_body_is_a_clean_client_error(body):
    assert Client().post(API, body, content_type="application/json").status_code == 400
    assert host.calls == []


def test_cross_issue_report_is_never_exposed():
    state = saved_state()
    state["autofix"]["blocks"][0]["artifacts"][0]["data"]["scope"]["group_id"] = 99
    with pytest.raises(NotFound):
        issue_summary(host.group, state)


@pytest.mark.parametrize("state", [{}, {"autofix": []}, {"autofix": {"blocks": "invalid"}}])
def test_bad_upstream_state_remains_an_error(state):
    with pytest.raises(NativeStateUnavailable):
        issue_summary(host.group, state)


def test_service_failure_is_not_concealed_as_no_report(monkeypatch):
    def failed(*args):
        raise NativeStateUnavailable()
    monkeypatch.setattr(host, "native_state", failed)
    assert Client().post(API, {}, content_type="application/json").status_code == 502


def test_summary_payload_matches_unmodified_pinned_sentry_model():
    source = os.getenv("STOOPWATCH_SENTRY_SOURCE")
    if not source:
        pytest.skip("Set STOOPWATCH_SENTRY_SOURCE to pristine pinned Sentry")
    filename = Path(source) / "src/sentry/seer/models/seer_api_models.py"
    tree = ast.parse(filename.read_text())
    selected = [node for node in tree.body if isinstance(node, ast.ClassDef)
                and node.name in {"SummarizeIssueScores", "SummarizeIssueResponse", "IssueSummary"}]
    assert len(selected) == 3
    namespace = {"BaseModel": BaseModel}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(filename), "exec"), namespace)
    for state in (saved_state(), {"autofix": None}):
        response = issue_summary(host.group, state)
        value = namespace["IssueSummary"].model_validate({
            "group_id": response["groupId"], "event_id": response["eventId"],
            "headline": response["headline"], "whats_wrong": response["whatsWrong"],
            "possible_cause": response["possibleCause"], "trace": response["trace"], "scores": response["scores"],
        })
        assert value.group_id == "12" and value.event_id == ""
