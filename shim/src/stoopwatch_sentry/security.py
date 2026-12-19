"""Small request contracts, independent of Sentry's changing import graph."""

import hashlib
import hmac
import json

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
