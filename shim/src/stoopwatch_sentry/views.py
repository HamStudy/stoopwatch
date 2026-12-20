"""Route composition with explicit host boundaries, also used by integration tests."""

import html
import logging
from importlib.resources import files
from uuid import UUID

from django.conf import settings
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.middleware.csrf import get_token
from django.urls import re_path
from rest_framework.exceptions import APIException, NotFound, ParseError, PermissionDenied
from rest_framework.response import Response

from .browser_urls import organization_segment
from .permissions import InvestigationWriteVisibility
from .security import browser_value, integer, object_body, scope_for, verify_body_signature

logger = logging.getLogger("stoopwatch.shim")
API_PREFIX = r"api/0/organizations/(?P<organization_id_or_slug>[^/]+)/issues/(?P<issue_id>[0-9]+)/stoopwatch/"


class SafeErrors:
    def handle_exception(self, exc):
        if isinstance(exc, APIException):
            return super().handle_exception(exc)
        logger.error("shim_operation_failed error_kind=%s", type(exc).__name__,
                     extra={"error_kind": type(exc).__name__})
        return private_response({"error": "operation_failed", "message": "The operation failed; inspect service logs"}, 500)


def private_response(body, status=200):
    response = Response(browser_value(body), status=status)
    response["Cache-Control"] = "private, no-store"
    return response


def render_page(request, asset, values):
    page = files("stoopwatch_sentry").joinpath(asset).read_text()
    substitutions = {"@@CSRF@@": get_token(request._request),
                     "@@NONCE@@": getattr(request._request, "csp_nonce", ""), **values}
    for key, value in substitutions.items():
        page = page.replace(key, html.escape(str(value), quote=True))
    response = HttpResponse(page, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = "private, no-store"
    return response


def build_urlpatterns(host):
    """Receive the Sentry boundary explicitly; tests supply a real DRF boundary."""
    class Permission(host.group_permission):
        scope_map = {**host.group_permission.scope_map,
                     "POST": ["event:read", "event:write", "event:admin"]}

    class Base(SafeErrors, host.group_endpoint):
        permission_classes = (Permission, InvestigationWriteVisibility)

    class InvestigationPage(Base):
        def get(self, request, group):
            host.authorize(request, group)
            organization_id = group.project.organization_id
            organization_slug = organization_segment(getattr(group, "organization", None), organization_id)
            prefix = f"/api/0/organizations/{organization_slug}/issues/{group.id}/"
            selected_run = request.query_params.get("run", "")
            if selected_run:
                try:
                    selected_run = str(UUID(selected_run))
                except (ValueError, TypeError, AttributeError):
                    raise ParseError("run must be a native investigation UUID") from None
            return render_page(request, "hunch.html", {
                "@@API@@": prefix + "autofix/", "@@EXTRAS@@": prefix + "stoopwatch/",
                "@@ISSUE_URL@@": f"/organizations/{organization_slug}/issues/{group.id}/",
                "@@ISSUE@@": getattr(group, "qualified_short_id", None) or group.title or str(group.id),
                "@@USER_ID@@": request.user.id, "@@SELECTED_RUN@@": selected_run,
            })

    class Brief(Base):
        def post(self, request, group):
            body = object_body(request.data)
            if set(body) != {"run_id"}:
                raise ParseError("Only run_id is accepted")
            host.authorize(request, group)
            run_id = integer(body["run_id"], "run_id")
            native_uuid = host.authorize_native_run(request, group, run_id)
            result, status = host.proxy_native("brief", {**scope_for(group), "run_id": run_id, "sentry_run_id": native_uuid})
            if status != 200:
                return private_response(result, status)
            if not isinstance(result.get("content"), str):
                raise ValueError("Invalid stored brief response")
            response = HttpResponse(result["content"], content_type="text/markdown; charset=utf-8")
            response["Content-Disposition"] = 'attachment; filename="hunch.md"'
            response["X-Content-Type-Options"] = "nosniff"
            response["Cache-Control"] = "private, no-store"
            return response

    class Cancel(Base):
        def post(self, request, group):
            body = object_body(request.data)
            if set(body) != {"run_id", "request_id", "expected_revision"}:
                raise ParseError("run_id, request_id and expected_revision are required")
            run_id = integer(body["run_id"], "run_id")
            revision = body["expected_revision"]
            if type(revision) is not int or revision < 0:
                raise ParseError("expected_revision must be a nonnegative integer")
            try:
                request_id = str(UUID(body["request_id"]))
            except (ValueError, TypeError, AttributeError):
                raise ParseError("request_id must be a UUID") from None
            host.authorize(request, group)
            native_uuid = host.authorize_native_run(request, group, run_id, write=True)
            result, status = host.proxy_native("update", {**scope_for(group), "run_id": run_id, "sentry_run_id": native_uuid,
                "payload": {"type": "stop", "request_id": request_id, "expected_revision": revision}})
            return private_response(result, status)

    class Bridge(Base):
        authentication_classes = (host.viewer_authentication,)

        def post(self, request, group):
            verify_body_signature(request._request, settings.SEER_API_SHARED_SECRET)
            body = object_body(request.data)
            operation = body.get("operation")
            # Settling already accepted work does not perform AI work or expose
            # artifacts. Opt-out must not strand the native run mirror.
            host.authorize(request, group, require_ai=operation != "native_mirror")
            fields = {"authorize": {"operation", "write"}, "native_mirror": {"operation", "run_id", "run_uuid"},
                      "repository": {"operation", "repository_id"}}
            if set(body) - fields.get(operation, {"operation"}):
                raise ParseError("Unexpected bridge fields")
            if operation == "authorize":
                write = body.get("write", False)
                if type(write) is not bool:
                    raise ParseError("write must be a boolean")
                host.authorize(request, group, write=write)
                result = {"scope": scope_for(group), "can_write": host.can_write_issue(request, group)}
            elif operation == "native_mirror":
                run_id = integer(body.get("run_id"), "run_id")
                try:
                    run_uuid = str(UUID(body["run_uuid"]))
                except (ValueError, TypeError, KeyError, AttributeError):
                    raise ParseError("run_uuid must be a UUID") from None
                result = {"ready": host.native_mirror_ready(group, run_id, run_uuid)}
            elif operation == "repository":
                result = host.describe_repository(group, body.get("repository_id"))
            elif operation in {"issue", "event", "repositories"}:
                result = host.evidence(group, operation)
            else:
                raise NotFound("Unknown bridge operation")
            return Response(result)

    class Dependencies(Base):
        authentication_classes = (host.viewer_authentication,)
        parser_classes = ()

        def perform_content_negotiation(self, request, force=False):
            renderer = self.get_renderers()[0]
            return renderer, renderer.media_type

        def get(self, request, group, repository_id, route):
            return self.relay(request, group, repository_id, route)

        def post(self, request, group, repository_id, route):
            return self.relay(request, group, repository_id, route)

        def relay(self, request, group, repository_id, route):
            from scm.errors import SCMCodedError
            from scm.git.grant import verify_grant
            from scm.git.relay import _route_operation
            from scm.git.types import GRANT_HEADER
            from sentry.scm.endpoints.scm_git import _request_body

            from .dependencies import DEPENDENCY_HEADER, make_dependency_git_server, verify_dependency

            host.authorize(request, group)
            repository = host.repository(group, integer(repository_id, "repository_id"))
            try:
                token = request.headers.get(GRANT_HEADER, "")
                grant = verify_grant(settings.SCM_GIT_GRANT_PUBLIC_KEYS, token)
                if grant.organization_id != group.project.organization_id:
                    raise PermissionDenied("Git grant organization does not match")
                query = request.META.get("QUERY_STRING", "")
                if _route_operation(request.method, route, query) != "fetch":
                    raise PermissionDenied("Dependency access permits fetch only")
                url = verify_dependency(request.headers.get(DEPENDENCY_HEADER, ""), token, grant)
                result = make_dependency_git_server(url).handle(
                    method=request.method, repository_id=repository.id, route=route, query=query,
                    headers=dict(request.headers), body=_request_body(request._request),
                )
            except SCMCodedError as error:
                logger.warning("dependency_fetch_refused failure_kind=%s organization_id=%s project_id=%s group_id=%s repository_id=%s",
                               error.code, group.project.organization_id, group.project_id, group.id, repository.id,
                               extra={"failure_kind": error.code,
                               "organization_id": group.project.organization_id, "project_id": group.project_id,
                               "group_id": group.id, "repository_id": repository.id})
                return Response({"error": "dependency_fetch_failed", "kind": error.code}, status=403)
            return StreamingHttpResponse(result.content, status=result.status_code, headers=result.headers)

    def asset(request, name):
        if name not in {"settings.js", "settings-model.js", "settings.css", "hunch.js", "hunch-model.js",
                        "hunch.css", "launcher.js", "launcher-module.js", "launcher.css", "theme.js", "theme.css",
                        "markdown.js", "vendor-marked.js", "vendor-dompurify.js", "hub.js", "hub.css"}:
            raise Http404()
        content_type = "application/javascript" if name.endswith(".js") else "text/css"
        response = HttpResponse(files("stoopwatch_sentry").joinpath(name).read_bytes(), content_type=content_type)
        response["X-Content-Type-Options"] = "nosniff"
        return response

    page_patterns = [
        re_path(r"^stoopwatch/(?P<organization_id_or_slug>[^/]+)/issues/(?P<issue_id>[0-9]+)/$",
                host.decorate(InvestigationPage).as_view(), name="stoopwatch-investigation"),
    ] if getattr(settings, "STOOPWATCH_ENABLED", False) else []
    return [
        *page_patterns,
        re_path(r"^stoopwatch/assets/(?P<name>[a-z-]+\.(?:js|css))$", asset, name="stoopwatch-asset"),
        re_path("^" + API_PREFIX + "brief/$", host.decorate(Brief).as_view(), name="stoopwatch-brief"),
        re_path("^" + API_PREFIX + "cancel/$", host.decorate(Cancel).as_view(), name="stoopwatch-cancel"),
        re_path("^" + API_PREFIX + "bridge/$", host.decorate(Bridge).as_view(), name="stoopwatch-bridge"),
        re_path("^" + API_PREFIX + r"dependencies/(?P<repository_id>[0-9]+)\.git/(?P<route>.+)$",
                host.decorate(Dependencies).as_view(), name="stoopwatch-dependency"),
    ]


def build_repository_urlpatterns(host):
    """Reuse native serializers, membership mutations and auditing via subclassing."""
    class Repositories(host.repository_list_endpoint):
        permission_classes = (host.project_settings_permission,)
        http_method_names = ["get", "post", "head", "options"]

        def get(self, request, project):
            host.authorize_project(request, project)
            return super().get(request, project)

        def post(self, request, project):
            host.authorize_project(request, project)
            return super().post(request, project)

    class Repository(host.repository_item_endpoint):
        permission_classes = (host.project_settings_permission,)
        http_method_names = ["delete", "options"]

        def delete(self, request, project, repo_id):
            host.authorize_project(request, project)
            return super().delete(request, project, integer(repo_id, "repository_id"))

    prefix = r"^api/0/projects/(?P<organization_id_or_slug>[^/]+)/(?P<project_id_or_slug>[^/]+)/stoopwatch/repositories/"
    return [re_path(prefix + "$", host.decorate(Repositories).as_view(), name="stoopwatch-repositories"),
            re_path(prefix + r"(?P<repo_id>[0-9]+)/$", host.decorate(Repository).as_view(), name="stoopwatch-repository")]
