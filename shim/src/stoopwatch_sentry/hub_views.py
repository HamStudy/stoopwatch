"""Hunch's organization hub, launched by Sentry's real Seer navigation link."""

from django.conf import settings
from django.urls import re_path
from rest_framework.renderers import JSONRenderer, TemplateHTMLRenderer

from .browser_urls import organization_segment
from .views import SafeErrors, private_response, render_page


def build_hub_urlpatterns(host):
    if not getattr(settings, "STOOPWATCH_ENABLED", False):
        return []

    class Hub(SafeErrors, host.organization_endpoint):
        authentication_classes = (host.session_authentication,)
        permission_classes = (host.organization_permission,)
        renderer_classes = (TemplateHTMLRenderer, JSONRenderer)
        http_method_names = ["get", "head", "options"]

        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            slug = getattr(organization, "slug", None) or str(organization.id)
            prefix = f"/api/0/organizations/{organization_segment(organization)}/"
            return render_page(request, "hub.html", {
                "@@ORGANIZATION@@": slug,
                "@@RUNS@@": prefix + "seer/runs/",
                "@@ISSUES@@": prefix + "issues/",
                "@@PROJECTS@@": prefix + "projects/",
            })

    class UnsupportedPermission(host.organization_permission):
        # Every method returns the same read-only capability refusal; none is a
        # workflow mutation. Keep native organization membership/SSO checks.
        scope_map = {method: ["org:read", "org:write", "org:admin"]
                     for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")}

    class UnsupportedAutomation(SafeErrors, host.organization_endpoint):
        authentication_classes = (host.session_authentication,)
        permission_classes = (UnsupportedPermission,)

        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            return private_response({
                "code": "unsupported_capability",
                "detail": "Hunch provides manual issue investigations and proposed-fix briefs. "
                          "Scheduled automations and workflow configuration are not provided.",
                "stoopwatch": {"hub_url": f"/stoopwatch/{organization.id}/"},
            }, 501)

        post = put = patch = delete = head = options = get

    page = host.decorate(Hub).as_view()
    return [
        re_path(r"^stoopwatch/(?P<organization_id_or_slug>[^/]+)/$", page, name="stoopwatch-hub"),
        re_path(r"^organizations/(?P<organization_id_or_slug>[^/]+)/seer/(?:automations(?:/.*)?)?$",
                page, name="stoopwatch-native-seer-hub"),
        # Compose project-settings routes first so their project access boundary
        # wins over this organization-level setup/onboarding fallback.
        re_path(r"^settings/(?P<organization_id_or_slug>[^/]+)/seer(?:/.*)?$",
                page, name="stoopwatch-native-seer-settings-hub"),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/seer/workflows/"
                r"(?:configs|runs)(?:/.*)?$", host.decorate(UnsupportedAutomation).as_view(),
                name="stoopwatch-unsupported-automations"),
    ]
