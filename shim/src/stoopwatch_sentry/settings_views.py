"""Session-authenticated settings and service-only, current-permission callbacks."""

import math

from django.conf import settings
from django.urls import re_path
from rest_framework.exceptions import ParseError
from rest_framework.permissions import BasePermission
from rest_framework.renderers import JSONRenderer, TemplateHTMLRenderer
from rest_framework.response import Response

from .browser_urls import organization_segment
from .security import object_body, verify_body_signature
from .views import SafeErrors, private_response, render_page


def settings_payload(value, allowed):
    value = object_body(value)
    if set(value) - allowed:
        raise ParseError("Unexpected settings fields")
    if "expected_revision" in allowed:
        revision = value.get("expected_revision")
        if type(revision) is not int or revision < 0:
            raise ParseError("expected_revision must be a nonnegative integer")
    return value


def bridge_write(request):
    verify_body_signature(request._request, settings.SEER_API_SHARED_SECRET)
    body = settings_payload(request.data, {"operation", "write"})
    if body.get("operation") != "authorize" or type(body.get("write")) is not bool:
        raise ParseError("An authorize operation and boolean write flag are required")
    return body["write"]


def build_settings_urlpatterns(host):
    class ProjectBase(SafeErrors, host.project_endpoint):
        authentication_classes = (host.session_authentication,)
        permission_classes = (host.project_settings_permission,)

    class Page(ProjectBase):
        renderer_classes = (TemplateHTMLRenderer, JSONRenderer)

        def get(self, request, project):
            host.authorize_project_settings(request, project)
            organization = organization_segment(project.organization, project.organization_id)
            return render_page(request, "settings.html", {
                "@@PROJECT@@": getattr(project, "slug", project.id),
                "@@ORGANIZATION@@": getattr(project.organization, "slug", project.organization_id),
                "@@API@@": f"/api/0/projects/{organization}/{project.id}/stoopwatch/settings/",
                "@@REPOSITORIES@@": f"/api/0/projects/{organization}/{project.id}/stoopwatch/repositories/",
                "@@AVAILABLE_REPOSITORIES@@": f"/api/0/organizations/{organization}/repos/",
                "@@PROFILES@@": f"/api/0/organizations/{organization}/stoopwatch/model-profiles/",
                "@@SETUP@@": f"/api/0/organizations/{organization}/stoopwatch/model-setup/",
                "@@CATALOG@@": f"/api/0/organizations/{organization}/stoopwatch/model-catalog/",
                "@@VALIDATE@@": f"/api/0/organizations/{organization}/stoopwatch/model-profiles/validate/",
                "@@TEST@@": f"/api/0/organizations/{organization}/stoopwatch/model-profiles/test/",
            })

    class ProfileVisibility(BasePermission):
        # Sentry audits every queried scope against endpoint declarations. This
        # declares the UI visibility query without widening the independent,
        # required ProjectSettingPermission admission check.
        scope_map = {"GET": ["org:write", "org:admin"], "POST": ["org:write", "org:admin"]}

    class ProjectSettings(ProjectBase):
        permission_classes = (host.project_settings_permission, ProfileVisibility)

        def get(self, request, project):
            return self.forward(request, project, "project_read", {})

        def post(self, request, project):
            payload = settings_payload(request.data, {"expected_revision", "settings"})
            return self.forward(request, project, "project_save", payload)

        def forward(self, request, project, action, payload):
            host.authorize_project_settings(request, project, write=action == "project_save")
            body, status = host.proxy_settings(action, {
                **payload, "organization_id": project.organization_id, "project_id": project.id,
            })
            if status == 200:
                body = {**body, "can_edit_project": host.can_edit_project(request, project),
                        "can_manage_profiles": host.can_manage_profiles(request)}
            return private_response(body, status)

    class ProfilePermission(host.organization_permission):
        scope_map = {**host.organization_permission.scope_map, "DELETE": ["org:write", "org:admin"]}

    class OrganizationBase(SafeErrors, host.organization_endpoint):
        authentication_classes = (host.session_authentication,)
        permission_classes = (ProfilePermission,)

    class Profiles(OrganizationBase):
        def get(self, request, organization):
            return self.forward(request, organization, "profiles_read", {})

        def post(self, request, organization):
            payload = settings_payload(request.data, profile_fields)
            return self.forward(request, organization, "profile_save", payload)

        def delete(self, request, organization):
            payload = settings_payload(request.data, {"name", "expected_revision"})
            return self.forward(request, organization, "profile_delete", payload)

        def forward(self, request, organization, action, payload):
            host.authorize_organization_settings(request, organization, write=action != "profiles_read")
            body, status = host.proxy_settings(action, {**payload, "organization_id": organization.id})
            return private_response(body, status)

    profile_fields = {"name", "expected_revision", "profile", "credentials", "clear_credentials"}

    class Setup(OrganizationBase):
        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            body, status = host.proxy_settings("setup_read", {"organization_id": organization.id})
            return private_response(body, status)

    class Catalog(OrganizationBase):
        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            payload = settings_payload(dict(request.query_params.items()), {"provider", "query", "catalog_provider", "refresh"})
            if "refresh" in payload:
                if payload["refresh"] not in {"true", "false"}:
                    raise ParseError("refresh must be true or false")
                payload["refresh"] = payload["refresh"] == "true"
            if not payload.get("provider"):
                raise ParseError("A provider is required")
            body, status = host.proxy_settings("catalog_read", {**payload, "organization_id": organization.id})
            return private_response(body, status)

    class ValidateProfile(OrganizationBase):
        action = "profile_validate"
        allowed = profile_fields

        def post(self, request, organization):
            host.authorize_organization_settings(request, organization, write=True)
            payload = settings_payload(request.data, self.allowed)
            timeout = None
            if self.action == "profile_test":
                seconds = payload.get("timeout_seconds")
                if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
                    raise ParseError("timeout_seconds must be a positive finite number")
                if payload.get("confirm_billable") is not True:
                    raise ParseError("Confirm the billable model test before continuing")
                # The backend bounds the whole probe and needs time to reap its worker.
                timeout = seconds + 10
            arguments = {"timeout": timeout} if timeout is not None else {}
            body, status = host.proxy_settings(self.action, {**payload, "organization_id": organization.id}, **arguments)
            return private_response(body, status)

    class TestProfile(ValidateProfile):
        action = "profile_test"
        allowed = profile_fields | {"confirm_billable", "timeout_seconds", "max_iterations"}

    # The callback uses POST as transport even for a read. Native endpoint object
    # checks establish read access first; the body-requested write is then checked
    # explicitly against current access, never against browser-supplied flags.
    class ProjectBridgePermission(host.project_settings_permission):
        scope_map = {**host.project_settings_permission.scope_map,
                     "POST": ["project:read", "project:write", "project:admin"]}

    class ProjectBridge(ProjectBase):
        authentication_classes = (host.viewer_authentication,)
        permission_classes = (ProjectBridgePermission,)

        def post(self, request, project):
            host.authorize_project_settings(request, project, write=bridge_write(request))
            return Response({"organization_id": project.organization_id, "project_id": project.id},
                            headers={"Cache-Control": "private, no-store"})

    class OrganizationBridgePermission(host.organization_permission):
        scope_map = {**host.organization_permission.scope_map,
                     "POST": ["org:read", "org:write", "org:admin"]}

    class OrganizationBridge(OrganizationBase):
        authentication_classes = (host.viewer_authentication,)
        permission_classes = (OrganizationBridgePermission,)

        def post(self, request, organization):
            host.authorize_organization_settings(request, organization, write=bridge_write(request))
            return Response({"organization_id": organization.id}, headers={"Cache-Control": "private, no-store"})

    project = r"api/0/projects/(?P<organization_id_or_slug>[^/]+)/(?P<project_id_or_slug>[^/]+)/stoopwatch/settings/"
    organization = r"api/0/organizations/(?P<organization_id_or_slug>[^/]+)/stoopwatch/"
    native_pages = [
        re_path(r"^settings/(?P<organization_id_or_slug>[^/]+)/projects/(?P<project_id_or_slug>[^/]+)/seer/?$",
                host.decorate(Page).as_view(), name="stoopwatch-native-project-settings"),
        re_path(r"^settings/(?P<organization_id_or_slug>[^/]+)/seer/projects/(?P<project_id_or_slug>[^/]+)/?$",
                host.decorate(Page).as_view(), name="stoopwatch-native-seer-project-settings"),
    ] if getattr(settings, "STOOPWATCH_ENABLED", False) else []
    return [
        *native_pages,
        re_path(r"^stoopwatch/(?P<organization_id_or_slug>[^/]+)/projects/(?P<project_id_or_slug>[^/]+)/settings/$",
                host.decorate(Page).as_view(), name="stoopwatch-settings-page"),
        re_path("^" + project + "$", host.decorate(ProjectSettings).as_view(), name="stoopwatch-settings"),
        re_path("^" + project + "bridge/$", host.decorate(ProjectBridge).as_view(), name="stoopwatch-settings-bridge"),
        re_path("^" + organization + "model-profiles/$", host.decorate(Profiles).as_view(), name="stoopwatch-profiles"),
        re_path("^" + organization + "model-setup/$", host.decorate(Setup).as_view(), name="stoopwatch-model-setup"),
        re_path("^" + organization + "model-catalog/$", host.decorate(Catalog).as_view(), name="stoopwatch-model-catalog"),
        re_path("^" + organization + "model-profiles/validate/$", host.decorate(ValidateProfile).as_view(),
                name="stoopwatch-profile-validate"),
        re_path("^" + organization + "model-profiles/test/$", host.decorate(TestProfile).as_view(),
                name="stoopwatch-profile-test"),
        re_path("^" + organization + "settings/bridge/$", host.decorate(OrganizationBridge).as_view(),
                name="stoopwatch-organization-settings-bridge"),
    ]
