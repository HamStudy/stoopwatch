"""Route composition with explicit host boundaries, also used by integration tests."""

import html
import logging
from importlib.resources import files

from django.conf import settings
from django.http import HttpResponse, StreamingHttpResponse
from django.middleware.csrf import get_token
from django.urls import re_path
from rest_framework.exceptions import APIException, NotFound, ParseError, PermissionDenied
from rest_framework.renderers import JSONRenderer, TemplateHTMLRenderer
from rest_framework.response import Response

from .security import browser_value, integer, object_body, request_payload, verify_body_signature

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
    for key, value in {"@@CSRF@@": get_token(request._request), **values}.items():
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
        permission_classes = (Permission,)

    class Page(Base):
        renderer_classes = (TemplateHTMLRenderer, JSONRenderer)

        def get(self, request, group):
            host.authorize(request, group)
            api = f"/api/0/organizations/{group.project.organization_id}/issues/{group.id}/stoopwatch/"
            values = {"@@API@@": api,
                      "@@REPOS@@": f"/api/0/projects/{group.project.organization_id}/{group.project_id}/stoopwatch/repositories/",
                      "@@AVAILABLE@@": f"/api/0/organizations/{group.project.organization_id}/repos/",
                      "@@SETTINGS@@": f"/stoopwatch/{group.project.organization_id}/projects/{group.project_id}/settings/",
                      "@@USER@@": str(request.user.id),
                      "@@ISSUE@@": str(group.id), "@@TITLE@@": str(getattr(group, "title", "Issue"))}
            return render_page(request, "page.html", values)

    class Action(Base):
        action = ""

        def post(self, request, group):
            payload = request_payload(self.action, request.data, group)
            host.authorize(request, group)
            body, status = host.proxy(self.action, payload)
            if self.action == "brief" and status == 200:
                if not isinstance(body.get("content"), str):
                    raise ValueError("Invalid stored brief response")
                response = HttpResponse(body["content"], content_type="text/markdown; charset=utf-8")
                # Attachment headers are application-owned, never model output.
                response["Content-Disposition"] = 'attachment; filename="hunch.md"'
                response["X-Content-Type-Options"] = "nosniff"
            else:
                response = Response(browser_value(body), status=status)
            response["Cache-Control"] = "private, no-store"
            return response

    class Bridge(Base):
        authentication_classes = (host.viewer_authentication,)

        def post(self, request, group):
            verify_body_signature(request._request, settings.SEER_API_SHARED_SECRET)
            host.authorize(request, group)
            body = object_body(request.data)
            if set(body) - {"operation", "repository_id"}:
                raise ParseError("Unexpected bridge fields")
            operation = body.get("operation")
            if operation == "repository":
                result = host.describe_repository(group, body.get("repository_id"))
            elif operation in {"authorize", "issue", "event", "repositories"}:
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
        if name not in {"page.js", "page.css", "settings.js", "settings-model.js", "settings.css"}:
            raise NotFound()
        content_type = "application/javascript" if name.endswith(".js") else "text/css"
        response = HttpResponse(files("stoopwatch_sentry").joinpath(name).read_bytes(), content_type=content_type)
        response["X-Content-Type-Options"] = "nosniff"
        return response

    patterns = [re_path(r"^stoopwatch/(?P<organization_id_or_slug>[^/]+)/(?P<issue_id>[0-9]+)/$",
                        host.decorate(Page).as_view(), name="stoopwatch-issue"),
                re_path(r"^stoopwatch/assets/(?P<name>page\.(?:js|css)|settings\.(?:js|css)|settings-model\.js)$", asset, name="stoopwatch-asset"),
                re_path("^" + API_PREFIX + "bridge/$", host.decorate(Bridge).as_view(), name="stoopwatch-bridge"),
                re_path("^" + API_PREFIX + r"dependencies/(?P<repository_id>[0-9]+)\.git/(?P<route>.+)$",
                        host.decorate(Dependencies).as_view(), name="stoopwatch-dependency")]
    for action in ("start", "state", "continue", "cancel", "brief"):
        patterns.append(re_path("^" + API_PREFIX + action + "/$",
                                host.decorate(Action).as_view(action=action), name=f"stoopwatch-{action}"))
    return patterns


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
