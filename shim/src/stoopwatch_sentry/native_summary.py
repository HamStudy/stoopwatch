"""Serve native issue summaries from authorized, already-completed Hunch reports.

This read path never starts a model, computes fixability or triggers automation.
An issue-level brief is not claimed to describe a separately requested event.
"""

import re

from django.urls import re_path
from rest_framework.exceptions import NotFound, ParseError

from .native_dispatch import NativeStateUnavailable
from .security import object_body, scope_for
from .views import SafeErrors, private_response


def summary_body(value):
    value = object_body(value)
    if set(value) - {"event_id"}:
        raise ParseError("Only event_id is accepted")
    event_id = value.get("event_id")
    if event_id is not None and not isinstance(event_id, str):
        raise ParseError("event_id must be a string")
    return event_id or None


def issue_summary(group, state, *, event_id=None):
    """Project report fields into Sentry's IssueSummary response contract."""
    result = {
        "groupId": str(group.id), "eventId": "", "headline": "", "whatsWrong": None,
        "possibleCause": None, "trace": None, "scores": None,
        "stoopwatch": {"provider": "hunch", "scope": "issue", "ready": False,
                       "reason": "not_ready", "message": "Run Hunch from this issue's Seer tab to prepare an investigation summary."},
    }
    if not isinstance(state, dict) or "autofix" not in state:
        raise NativeStateUnavailable("The investigation service returned an invalid summary state.")
    run = state["autofix"]
    if run is None:
        return result
    if not isinstance(run, dict) or not isinstance(run.get("blocks"), list):
        raise NativeStateUnavailable("The investigation service returned an invalid summary state.")
    hunch = next((artifact.get("data") for block in reversed(run["blocks"])
                  for artifact in block.get("artifacts", []) if artifact.get("key") == "hunch"), None)
    if hunch is None:
        # Dispatch can be pending or failed before a Hunch report exists.
        return result
    if not isinstance(hunch, dict) or hunch.get("scope") != scope_for(group):
        raise NotFound("The investigation does not belong to this issue")
    report = hunch.get("report")
    if report is None:
        return result
    if not isinstance(report, dict) or any(not isinstance(report.get(key), str) or not report[key].strip()
                                          for key in ("summary", "diagnosis", "confidence")):
        raise NativeStateUnavailable("The investigation service returned an invalid stored summary.")
    inspected_event_id = hunch.get("event_id")
    if inspected_event_id is not None and (not isinstance(inspected_event_id, str)
                                          or not re.fullmatch(r"[a-f0-9]{32}", inspected_event_id)):
        raise NativeStateUnavailable("The investigation service returned an invalid inspected event identity.")
    if event_id is not None and (not inspected_event_id or event_id.lower() != inspected_event_id):
        result["stoopwatch"].update(reason="event_not_available", message=
            "Hunch has no saved investigation for the requested event. The saved report is not relabeled as a different event.")
        return result
    # Native UI prefers whatsWrong over headline and appends possibleCause.
    # Keep attribution in that visible field, and retain the report's confidence.
    result.update(eventId=inspected_event_id or "", headline=report["summary"], whatsWrong=f"**Hunch investigation.** {report['summary']}",
                  possibleCause=f"Diagnosis ({report['confidence']}): {report['diagnosis']}")
    result["stoopwatch"].update(ready=True, reason=None,
        message="Summary from the saved Hunch investigation; no new model request was made.",
        runId=run.get("run_id"), revision=hunch.get("revision"), reportStatus=report.get("status"))
    if inspected_event_id:
        result["stoopwatch"]["scope"] = "event"
    return result


def build_summary_urlpatterns(host):
    class SummaryPermission(host.group_permission):
        # POST is the stock summary transport, but this adapter only reads a
        # saved report. It must not require permission to start a paid model run.
        scope_map = {**host.group_permission.scope_map,
                     "POST": ["event:read", "event:write", "event:admin"]}

    class IssueSummary(SafeErrors, host.group_endpoint):
        permission_classes = (SummaryPermission,)
        http_method_names = ["post", "options"]

        def post(self, request, group):
            event_id = summary_body(request.data)
            host.authorize(request, group)
            state = host.native_state(request, group)
            return private_response(issue_summary(group, state, event_id=event_id))

    return [re_path(
        r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/issues/(?P<issue_id>[0-9]+)/summarize/$",
        host.decorate(IssueSummary).as_view(), name="stoopwatch-issue-summary")]
