"""Small request contracts, independent of Sentry's changing import graph."""

import hashlib
import hmac
import json
from uuid import UUID

from rest_framework.exceptions import ParseError, PermissionDenied


def object_body(value):
    if not isinstance(value, dict):
        raise ParseError("A JSON object is required")
    return value


def integer(value, name):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ParseError(f"{name} must be a positive integer")
    return value


def scope_for(group):
    return {"organization_id": group.project.organization_id,
            "project_id": group.project_id, "group_id": group.id}


def request_payload(action, value, group):
    value = object_body(value)
    read_action = action in {"state", "brief"}
    allowed = {"run_id"} if read_action else {"request_id", "run_id", "expected_revision"}
    if action in {"start", "continue"}:
        allowed |= {"capability", "stage", "instruction"}
    if set(value) - allowed:
        raise ParseError("Unexpected request fields")
    result = {"scope": scope_for(group)}
    if not read_action:
        try:
            result["request_id"] = str(UUID(value["request_id"]))
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ParseError("A request_id UUID is required") from None
    if action != "start":
        result["run_id"] = integer(value.get("run_id"), "run_id")
    elif value.get("run_id") is not None:
        raise ParseError("A new run cannot have a run_id")
    if action in {"start", "continue"}:
        if value.get("capability", "hunch") != "hunch":
            raise ParseError("This page supports the Hunch capability")
        result["capability"] = "hunch"
        stage = value.get("stage", "investigate" if action == "start" else None)
        if stage not in {"investigate", "refine"}:
            raise ParseError("Unknown stage")
        if action == "start" and stage != "investigate":
            raise ParseError("A new run starts with investigation")
        result["stage"] = stage
    if "instruction" in value:
        if value["instruction"] is not None and not isinstance(value["instruction"], str):
            raise ParseError("instruction must be text")
        result["instruction"] = value["instruction"]
    if action in {"continue", "cancel"} and "expected_revision" not in value:
        raise ParseError("expected_revision is required")
    if "expected_revision" in value:
        revision = value["expected_revision"]
        if isinstance(revision, str) and revision.isascii() and revision.isdecimal():
            revision = int(revision)
        if type(revision) is not int or revision < 0:
            raise ParseError("expected_revision must be a nonnegative integer")
        result["expected_revision"] = revision
    return result


def verify_body_signature(request, secret):
    """Pair native viewer authentication with the service's exact-byte signature."""
    if not isinstance(secret, str) or not secret:
        raise PermissionDenied("Stoopwatch signing is not configured")
    expected = "Rpcsignature rpc0:" + hmac.new(secret.encode(), request.body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get("Authorization", ""), expected):
        raise PermissionDenied("Invalid Stoopwatch signature")


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def browser_value(value):
    """Keep native bigint identifiers exact in browsers without changing bridge JSON."""
    if type(value) is int and abs(value) > 9007199254740991:
        return str(value)
    if isinstance(value, dict):
        return {key: browser_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [browser_value(item) for item in value]
    return value
