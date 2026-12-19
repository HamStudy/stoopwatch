"""Hunch readiness on Sentry's native setup endpoints.

Workflow requests stay on Sentry's own Autofix endpoints. Only setup needs the
local model configuration that the hosted product does not know about.
"""

from django.middleware.csrf import get_token
from django.urls import re_path
from rest_framework.exceptions import ParseError

from .security import scope_for
from .views import SafeErrors, private_response


def build_native_urlpatterns(host):
    class GroupSetup(SafeErrors, host.group_endpoint):
        permission_classes = (host.group_permission,)

        def get(self, request, group):
            host.authorize(request, group)
            get_token(request._request)
            result, status = host.proxy_native("setup", scope_for(group))
            if status != 200:
                return private_response(result, status)
            if not isinstance(result.get("ready"), bool) or not isinstance(result.get("problems"), list):
                raise ValueError("Invalid Hunch setup response")
            native = host.native_setup_details(request, group)
            settings_url = f"/stoopwatch/{group.project.organization_id}/projects/{group.project_id}/settings/?popup=1"
            return private_response({**native, "stoopwatch": {
                **result, "name": "Hunch", "settings_url": settings_url,
                "can_write": host.can_write_issue(request, group),
            }})

    class OrganizationSetup(SafeErrors, host.organization_seer_setup_endpoint):
        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            response = super().get(request, organization)
            if response.status_code != 200:
                return response
            if not isinstance(response.data, dict):
                raise ParseError("Invalid organization setup response")
            return private_response({**response.data, "stoopwatch": {
                "name": "Hunch", "enabled": True,
                "description": "Investigates issues and prepares a proposed fix for an external coding agent.",
                "capabilities": ["investigate", "solution", "refine", "cancel", "brief"],
            }})

    return [
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/issues/(?P<issue_id>[0-9]+)/autofix/setup/$",
                host.decorate(GroupSetup).as_view(), name="stoopwatch-autofix-setup"),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/seer/setup-check/$",
                host.decorate(OrganizationSetup).as_view(), name="stoopwatch-organization-setup"),
    ]
