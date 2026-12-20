"""A small read-only evidence adapter for Sentry's existing public Seer RPC.

Organization, issue and caller identity come from the accepted job, never from
model arguments. Sentry applies its normal current-membership/project filters.
"""

import hashlib
import re
from datetime import UTC, datetime

from .domain import StoopwatchError
from .sentry import encoded

RPC_ARGUMENTS = {
    "get_issue_ownership": frozenset({"issue_id"}),
    "get_issue_committers": frozenset({"issue_id", "start", "end"}),
    "get_trace_waterfall": frozenset({"trace_id", "additional_attributes"}),
    "get_log_attributes_for_trace": frozenset({"trace_id", "message_substring", "start", "end", "limit", "project_slugs"}),
    "get_project_members": frozenset({"project_id", "limit"}),
}
EVIDENCE_METHODS = frozenset(RPC_ARGUMENTS) - {"get_project_members"}


def trace_projects(value):
    """Sentry SerializedEvent requires project_id on every nested trace item."""
    if value == {}:
        return set()
    if not isinstance(value, dict) or not isinstance(value.get("trace"), list):
        raise StoopwatchError("sentry_unavailable", "Sentry returned an invalid trace evidence shape")
    pending, projects = list(value["trace"]), set()
    while pending:
        item = pending.pop()
        if not isinstance(item, dict) or type(item.get("project_id")) is not int or item["project_id"] <= 0:
            raise StoopwatchError("sentry_unavailable", "Sentry trace evidence has no reliable project identity")
        projects.add(item["project_id"])
        for key in ("children", "errors", "occurrences"):
            nested = item.get(key, [])
            if not isinstance(nested, list):
                raise StoopwatchError("sentry_unavailable", "Sentry returned an invalid nested trace evidence shape")
            pending.extend(nested)
    return projects


def validate_log_project(value, project_id):
    """Native log attributes include project.id; guard slug reassignment races."""
    if not isinstance(value, dict) or not isinstance(value.get("data"), list):
        raise StoopwatchError("sentry_unavailable", "Sentry returned an invalid log evidence shape")
    for row in value["data"]:
        attributes = row.get("attributes") if isinstance(row, dict) else None
        identity = attributes.get("project.id") if isinstance(attributes, dict) else None
        actual = identity.get("value") if isinstance(identity, dict) else None
        if type(actual) is not int or actual != project_id:
            raise StoopwatchError("sentry_unavailable", "Sentry log evidence does not match the selected project")


def event_identity(event, scope):
    """Only use identity carried by the actual fetched event, never a request hint."""
    if not isinstance(event, dict):
        return None
    for key, expected in (("groupID", scope.group_id), ("projectID", scope.project_id)):
        if event.get(key) is not None and str(event[key]) != str(expected):
            raise StoopwatchError("forbidden", "The collected event does not belong to this issue")
    identifier = event.get("eventID") or event.get("id")
    return identifier.lower() if isinstance(identifier, str) and re.fullmatch(r"[a-fA-F0-9]{32}", identifier) else None


class SentryEvidence:
    def __init__(self, bridge, scope, principal, event, *, project_ids=()):
        self.bridge, self.scope, self.principal = bridge, scope, principal
        self.project_ids = set(project_ids)
        contexts = event.get("contexts") if isinstance(event, dict) else None
        trace = contexts.get("trace") if isinstance(contexts, dict) else None
        self.trace_id = trace.get("trace_id") if isinstance(trace, dict) else None

    async def read(self, operation, arguments):
        if not isinstance(operation, str) or operation not in EVIDENCE_METHODS or not isinstance(arguments, dict):
            raise StoopwatchError("invalid_request", "Unknown Sentry evidence tool")
        allowed = RPC_ARGUMENTS[operation] - {"issue_id", "project_slugs"}
        if set(arguments) - allowed:
            raise StoopwatchError("invalid_request", "Unexpected Sentry evidence arguments")
        arguments = {key: value for key, value in arguments.items() if value is not None}
        if "issue_id" in RPC_ARGUMENTS[operation]:
            arguments["issue_id"] = str(self.scope.group_id)
        if "trace_id" in allowed:
            trace_id = arguments.get("trace_id", self.trace_id)
            if not isinstance(trace_id, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", trace_id):
                raise StoopwatchError("invalid_request", "Supply a full trace ID from collected Sentry evidence")
            arguments["trace_id"] = trace_id.lower()
        if operation == "get_log_attributes_for_trace":
            # Do not introduce a Stoopwatch result cap; Sentry owns its query policy.
            arguments.setdefault("limit", None)
        await self.bridge.authorize(self.scope, self.principal)
        if operation == "get_log_attributes_for_trace":
            issue = await self.bridge.call(self.scope, self.principal, "issue")
            slug = issue.get("project_slug")
            if not isinstance(slug, str) or not slug:
                raise StoopwatchError("not_found", "Sentry has no current project identity for the log query")
            arguments["project_slugs"] = [slug]
        data = await self.bridge.evidence_rpc(self.scope, self.principal, operation, arguments)
        if data is None:
            raise StoopwatchError("not_found", "Sentry has no accessible evidence for this request")
        if (isinstance(data, dict) and "issue_id" in RPC_ARGUMENTS[operation]
                and data.get("project_id") != self.scope.project_id):
            raise StoopwatchError("forbidden", "The returned evidence does not belong to this project")
        if operation == "get_log_attributes_for_trace":
            validate_log_project(data, self.scope.project_id)
        projects = trace_projects(data) if operation == "get_trace_waterfall" else {self.scope.project_id}
        # Repeat native project authorization before the evidence can leave the
        # parent, and retain every project for later saved-report readers.
        await self.bridge.authorize_evidence_projects(self.scope, self.principal, projects)
        self.project_ids.update(projects)
        collected_at = datetime.now(UTC).isoformat()
        digest = hashlib.sha256(encoded(data)).hexdigest()
        source_id = f"sentry:{operation}:{digest}"
        return {"source_id": source_id, "data": data,
                "provenance": {"kind": "sentry", "operation": operation, "sha256": digest,
                               "collected_at": collected_at, "project_ids": sorted(projects)}}
