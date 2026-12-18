"""Pinned Sentry integration boundary. Imports do not modify native modules."""

import logging
from urllib.parse import urlsplit

from django.conf import settings
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from .security import integer, json_bytes, scope_for

logger = logging.getLogger("stoopwatch.shim")


class BackendUnavailable(APIException):
    status_code = 502
    default_detail = "Stoopwatch is temporarily unavailable"
    default_code = "backend_unavailable"


class SentryHost:
    def __init__(self):
        from sentry.api.authentication import ViewerContextAuthentication
        from sentry.api.base import cell_silo_endpoint
        from sentry.api.bases.project import ProjectSettingPermission
        from sentry.issues.endpoints.bases.group import GroupEndpoint, GroupPermission
        from sentry.seer.endpoints.project_seer_repos import ProjectSeerRepoEndpoint, ProjectSeerReposEndpoint

        self.group_endpoint = GroupEndpoint
        self.group_permission = GroupPermission
        self.viewer_authentication = ViewerContextAuthentication
        self.decorate = cell_silo_endpoint
        self.repository_list_endpoint = ProjectSeerReposEndpoint
        self.repository_item_endpoint = ProjectSeerRepoEndpoint
        self.project_settings_permission = ProjectSettingPermission

    def authorize_project(self, request, project):
        from sentry.auth.principal import acting_user_id

        if not getattr(settings, "STOOPWATCH_ENABLED", False):
            raise NotFound("Stoopwatch is not enabled")
        if project.organization.get_option("sentry:hide_ai_features"):
            raise PermissionDenied("AI features are disabled for this organization")
        if acting_user_id(request.user) is None:
            raise PermissionDenied("An initiating Sentry user is required")

    def authorize(self, request, group):
        from sentry.auth.principal import acting_user_id
        from sentry.viewer_context import ActorType, viewer_context_from_header

        if not getattr(settings, "STOOPWATCH_ENABLED", False):
            raise NotFound("Stoopwatch is not enabled")
        if group.organization.get_option("sentry:hide_ai_features"):
            raise PermissionDenied("AI features are disabled for this organization")
        if acting_user_id(request.user) is None:
            raise PermissionDenied("An initiating Sentry user is required")
        header = request.headers.get("X-Viewer-Context")
        if header:
            context = viewer_context_from_header(header)
            if context is None or context.actor.type == ActorType.SERVICE_ACCOUNT:
                raise PermissionDenied("A signed human viewer context is required")
            if context.organization_id != group.project.organization_id:
                raise PermissionDenied("Viewer context organization does not match")
            if context.project_id is not None and context.project_id != group.project_id:
                raise PermissionDenied("Viewer context project does not match")
        if not request.access.has_any_project_scope(group.project, ["event:read", "event:write", "event:admin"]):
            raise PermissionDenied("The required project read scope is missing")

    def proxy(self, action, payload):
        from sentry.net.http import connection_from_url
        from sentry.seer.signed_seer_api import make_signed_seer_api_request

        url = getattr(settings, "STOOPWATCH_URL", "")
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
            raise BackendUnavailable("STOOPWATCH_URL must be a service origin")
        try:
            response = make_signed_seer_api_request(
                connection_from_url(url), f"/api/runs/{action}", body=json_bytes(payload), retries=0,
                timeout=getattr(settings, "STOOPWATCH_TIMEOUT", 30),
            )
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid backend response")
            if response.status >= 500:
                logger.error("backend_response_failed operation=%s http_status=%s", action, response.status,
                             extra={"operation": action, "http_status": response.status})
            return body, response.status
        except APIException:
            raise
        except Exception as error:
            logger.error("backend_request_failed operation=%s error_kind=%s", action, type(error).__name__,
                         extra={"operation": action, "error_kind": type(error).__name__})
            raise BackendUnavailable() from None

    def evidence(self, group, operation):
        from sentry.api.serializers import EventSerializer, serialize
        from sentry.seer.agent.tools import get_issue_details
        from sentry.seer.autofix.utils import read_preference_from_sentry_db

        if operation == "authorize":
            return {"scope": scope_for(group)}
        if operation == "issue":
            details = get_issue_details(organization_id=group.project.organization_id, issue_id=str(group.id))
            return {**(details.dict() if details is not None else {}),
                    "issue_url": group.get_absolute_url(),
                    "organization_slug": group.organization.slug,
                    "details_available": details is not None}
        if operation == "event":
            event = group.get_latest_event()
            return serialize(event, user=None, serializer=EventSerializer()) if event else None
        if operation == "repositories":
            preferences = read_preference_from_sentry_db(group.project)
            return preferences.dict()
        raise NotFound("Unknown evidence operation")

    def repository(self, group, repository_id):
        from sentry.constants import ObjectStatus
        from sentry.integrations.services.integration.service import integration_service
        from sentry.models.repository import Repository
        from sentry.seer.models.project_repository import SeerProjectRepository

        repository_id = integer(repository_id, "repository_id")
        if not SeerProjectRepository.objects.filter(project_repository__project_id=group.project_id,
                                                    project_repository__repository_id=repository_id).exists():
            raise PermissionDenied("Repository is not linked to this project's Seer settings")
        try:
            repo = Repository.objects.get(id=repository_id, organization_id=group.project.organization_id,
                                          status=ObjectStatus.ACTIVE)
        except Repository.DoesNotExist:
            raise NotFound("Repository is unavailable") from None
        if not repo.integration_id:
            raise PermissionDenied("Repository has no active integration")
        integrations = integration_service.get_integrations(
            organization_id=group.project.organization_id, status=ObjectStatus.ACTIVE,
            org_integration_status=ObjectStatus.ACTIVE,
        )
        if not any(item.id == repo.integration_id for item in integrations):
            raise PermissionDenied("Repository has no active integration")
        return repo

    def describe_repository(self, group, repository_id):
        from sentry.scm.private.helpers import make_fetchers

        repo = self.repository(group, repository_id)
        value = make_fetchers().fetch_repository(group.project.organization_id, repo.id)
        if value is None or not value["is_active"]:
            raise PermissionDenied("Repository integration is unavailable")
        return {"repository_id": repo.id, "external_id": repo.external_id,
                "full_name": repo.config.get("path") or repo.name,
                "provider": value["provider_name"], "integration_id": repo.integration_id}
