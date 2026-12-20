"""Scope declarations for visibility checks, separate from endpoint admission."""

from rest_framework.permissions import BasePermission


class InvestigationWriteVisibility(BasePermission):
    # Native auditing checks every queried scope. This class declares the
    # optional write-capability query without changing the required read scope
    # in the endpoint's independent GroupPermission admission check.
    scope_map = {"GET": ["seer:write"], "POST": ["seer:write"]}


class ProjectInvestigationVisibility(BasePermission):
    # Organization routes additionally authorize each issue's project. Declare
    # those queried scopes without weakening the independent org admission.
    scope_map = {method: ["event:read", "event:write", "event:admin", "seer:write", "org:write", "org:admin"]
                 for method in ("GET", "POST")}
