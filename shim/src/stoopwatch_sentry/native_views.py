"""Shim-owned native Autofix routes using unmodified Sentry run contracts."""

from django.middleware.csrf import get_token
from django.urls import re_path

from .browser_urls import organization_segment
from .native_dispatch import command_body, repository_state
from .native_explorer import build_explorer_urlpatterns
from .permissions import InvestigationWriteVisibility, ProjectInvestigationVisibility
from .security import scope_for
from .views import SafeErrors, private_response


def billing_gate():
    # These are native admission booleans, not hosted credit balances. Hunch's
    # deployment pays its own provider; Sentry credits/scanning do not apply.
    return {"hasAutofixQuota": True, "hasScannerQuota": False,
            "managedBy": "stoopwatch", "usesSentryCredits": False}


def build_native_urlpatterns(host):
    class InvestigationPermission(host.group_permission):
        # Match native Autofix analysis scopes without its hosted-product gate.
        scope_map = {**host.group_permission.scope_map, "POST": ["event:write", "event:admin", "seer:write"]}

    class Investigation(SafeErrors, host.group_endpoint):
        permission_classes = (InvestigationPermission,)
        http_method_names = ["get", "post", "head", "options"]

        def get(self, request, group):
            host.authorize(request, group)
            return private_response(host.native_state(request, group))

        def post(self, request, group):
            host.authorize(request, group, write=True)
            result, status = host.native_dispatch(request, group, command_body(request.data))
            return private_response(result, status)

    class Repositories(SafeErrors, host.group_endpoint):
        permission_classes = (host.group_permission,)

        def get(self, request, group):
            host.authorize(request, group)
            return private_response(repository_state(host.native_state(request, group)))

    class GroupSetup(SafeErrors, host.group_endpoint):
        permission_classes = (host.group_permission, InvestigationWriteVisibility)

        def get(self, request, group):
            host.authorize(request, group)
            get_token(request._request)
            result, status = host.proxy_native("setup", scope_for(group))
            if status != 200:
                return private_response(result, status)
            if not isinstance(result.get("ready"), bool) or not isinstance(result.get("problems"), list):
                raise ValueError("Invalid Hunch setup response")
            native = host.native_setup_details(request, group)
            organization = organization_segment(getattr(group, "organization", None), group.project.organization_id)
            settings_url = f"/stoopwatch/{organization}/projects/{group.project_id}/settings/?popup=1"
            return private_response({**native,
                "integration": {"ok": result["ready"], "reason": None if result["ready"] else "hunch_configuration_required"},
                "billing": billing_gate(), "autofixEnabled": False,
                "setupAcknowledgement": {"orgHasAcknowledged": True, "userHasAcknowledged": True},
                "stoopwatch": {**result, "name": "Hunch", "settings_url": settings_url,
                    "repository_requirement": "optional", "acknowledgement_required": False,
                    "can_write": host.can_write_issue(request, group)}})

    class OrganizationPermission(host.organization_permission):
        scope_map = {"GET": ["org:read"]}

    class OrganizationSetup(SafeErrors, host.organization_endpoint):
        permission_classes = (OrganizationPermission, ProjectInvestigationVisibility)

        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            return private_response({"billing": billing_gate(), "hasFreeAutofixAccess": False,
                "setupAcknowledgement": {"orgHasAcknowledged": True, "userHasAcknowledged": True},
                "stoopwatch": {"name": "Hunch", "enabled": True, "acknowledgement_required": False,
                    "description": "Investigates issues and prepares a proposed fix for an external coding agent.",
                    "capabilities": ["investigate", "solution", "refine", "cancel", "brief"]}})

    class OrganizationOnboarding(OrganizationSetup):
        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            return private_response({**host.native_organization_setup_details(organization),
                "isAutofixEnabled": True, "isSeerConfigured": True,
                "stoopwatch": {"name": "Hunch", "repository_requirement": "optional",
                    "configuration_scope": "project", "project_readiness_checked_on_issue": True}})

    return [*build_explorer_urlpatterns(host),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/issues/(?P<issue_id>[0-9]+)/autofix/$",
                host.decorate(Investigation).as_view(), name="stoopwatch-autofix"),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/issues/(?P<issue_id>[0-9]+)/autofix/repos/$",
                host.decorate(Repositories).as_view(), name="stoopwatch-autofix-repositories"),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/issues/(?P<issue_id>[0-9]+)/autofix/setup/$",
                host.decorate(GroupSetup).as_view(), name="stoopwatch-autofix-setup"),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/seer/setup-check/$",
                host.decorate(OrganizationSetup).as_view(), name="stoopwatch-organization-setup"),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/seer/onboarding-check/$",
                host.decorate(OrganizationOnboarding).as_view(), name="stoopwatch-organization-onboarding"),
    ]
