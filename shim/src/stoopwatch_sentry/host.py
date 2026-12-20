"""Pinned Sentry integration boundary. Imports do not modify native modules."""

import logging
from urllib.parse import urlsplit

from django.conf import settings
from rest_framework.exceptions import APIException, NotFound, PermissionDenied

from .security import integer, json_bytes

logger = logging.getLogger("stoopwatch.shim")


class BackendUnavailable(APIException):
    status_code = 502
    default_detail = "Stoopwatch is temporarily unavailable"
    default_code = "backend_unavailable"


class NativeMirrorConflict(APIException):
    status_code = 409
    default_detail = "Sentry cannot receive this investigation result."
    default_code = "native_mirror_conflict"


class SentryHost:
    def __init__(self):
        from sentry.api.authentication import SessionNoAuthTokenAuthentication, ViewerContextAuthentication
        from sentry.api.base import cell_silo_endpoint
        from sentry.api.bases.organization import OrganizationEndpoint, OrganizationPermission
        from sentry.api.bases.project import ProjectEndpoint, ProjectSettingPermission
        from sentry.issues.endpoints.bases.group import GroupEndpoint, GroupPermission
        from sentry.seer.endpoints.project_seer_repos import ProjectSeerRepoEndpoint, ProjectSeerReposEndpoint

        self.group_endpoint = GroupEndpoint
        self.group_permission = GroupPermission
        self.viewer_authentication = ViewerContextAuthentication
        self.decorate = cell_silo_endpoint
        self.repository_list_endpoint = ProjectSeerReposEndpoint
        self.repository_item_endpoint = ProjectSeerRepoEndpoint
        self.project_settings_permission = ProjectSettingPermission
        self.project_endpoint = ProjectEndpoint
        self.organization_endpoint = OrganizationEndpoint
        self.organization_permission = OrganizationPermission
        self.session_authentication = SessionNoAuthTokenAuthentication

    def authorize_project(self, request, project):
        self._authorize_actor(request, project.organization, project.organization_id, project.id)

    def _authorize_actor(self, request, organization, organization_id, project_id=None, *, require_ai=True):
        from sentry.auth.principal import acting_user_id
        from sentry.viewer_context import ActorType, get_acting_user_id, viewer_context_from_header

        if not getattr(settings, "STOOPWATCH_ENABLED", False):
            raise NotFound("Stoopwatch is not enabled")
        if require_ai and organization.get_option("sentry:hide_ai_features"):
            raise PermissionDenied("AI features are disabled for this organization")
        user_id = acting_user_id(request.user)
        if user_id is None:
            raise PermissionDenied("An initiating Sentry user is required")
        header = request.headers.get("X-Viewer-Context")
        if header:
            context = viewer_context_from_header(header)
            if context is None or context.actor.type == ActorType.SERVICE_ACCOUNT:
                raise PermissionDenied("A signed human viewer context is required")
            if get_acting_user_id(context) != user_id:
                raise PermissionDenied("Viewer context actor does not match")
            if context.organization_id != organization_id:
                raise PermissionDenied("Viewer context organization does not match")
            if project_id is not None and context.project_id is not None and context.project_id != project_id:
                raise PermissionDenied("Viewer context project does not match")

    def authorize(self, request, group, *, write=False, require_ai=True):
        self._authorize_actor(request, group.organization, group.project.organization_id, group.project_id,
                              require_ai=require_ai)
        if not request.access.has_any_project_scope(group.project, ["event:read", "event:write", "event:admin"]):
            raise PermissionDenied("The required project read scope is missing")
        if write and not self.can_write_issue(request, group):
            raise PermissionDenied("The required investigation write scope is missing")

    def can_write_issue(self, request, group):
        return request.access.has_any_project_scope(group.project, ["event:write", "event:admin", "seer:write"])

    def can_edit_project(self, request, project):
        return request.access.has_any_project_scope(project, ["project:write", "project:admin"])

    def can_manage_profiles(self, request):
        return any(request.access.has_scope(scope) for scope in ("org:write", "org:admin"))

    def authorize_project_settings(self, request, project, *, write=False):
        self.authorize_project(request, project)
        scopes = ["project:write", "project:admin"] if write else ["project:read", "project:write", "project:admin"]
        if not request.access.has_any_project_scope(project, scopes):
            raise PermissionDenied("The required project settings scope is missing")

    def authorize_organization_settings(self, request, organization, *, write=False):
        self._authorize_actor(request, organization, organization.id)
        scopes = ["org:write", "org:admin"] if write else ["org:read", "org:write", "org:admin"]
        if not any(request.access.has_scope(scope) for scope in scopes):
            raise PermissionDenied("The required organization settings scope is missing")

    def authorize_native_run(self, request, group, run_id, *, write=False):
        from sentry.seer.autofix.feature.dispatch import require_autofix_run_for_group
        from sentry.seer.models import SeerPermissionError

        if write and not self.can_write_issue(request, group):
            raise PermissionDenied("The required investigation write scope is missing")
        try:
            mirror = require_autofix_run_for_group(group, run_id, sources=("autofix",))
        except SeerPermissionError:
            raise NotFound("The investigation does not belong to this issue") from None
        return str(mirror.run.uuid)

    def native_mirror_ready(self, group, run_id, run_uuid):
        from sentry.seer.models.run import SeerAgentRun, SeerRunMirrorStatus
        mirror = SeerAgentRun.objects.filter(
            run__organization_id=group.project.organization_id, run__uuid=run_uuid,
            group_id=group.id, project_id=group.project_id,
        ).select_related("run").first()
        if mirror is None:
            raise NotFound("The native investigation mirror no longer exists for this issue")
        if mirror.run.mirror_status == SeerRunMirrorStatus.FAILED:
            raise NativeMirrorConflict("The native investigation mirror failed; inspect Sentry's outbox before retrying delivery")
        if mirror.run.seer_run_state_id is None:
            return False
        if mirror.run.seer_run_state_id != run_id:
            raise NativeMirrorConflict("The native investigation mirror references a different run")
        return True

    def native_dispatch(self, request, group, command):
        from .native_dispatch import dispatch
        return dispatch(request, group, command)

    def native_state(self, request, group):
        from .native_dispatch import read
        return read(request, group)

    def native_setup_details(self, request, group):
        from sentry.seer.autofix.utils import has_project_connected_repos

        return {"seerReposLinked": has_project_connected_repos(group.organization, group.project)}

    def native_organization_setup_details(self, organization):
        from sentry.seer.endpoints.organization_seer_onboarding_check import has_supported_scm_integration

        return {"hasSupportedScmIntegration": has_supported_scm_integration(organization)}

    def proxy_native(self, action, payload):
        paths = {"setup": "/v1/automation/agent/setup", "brief": "/v1/automation/explorer/brief",
                 "update": "/v1/automation/explorer/update"}
        return self._proxy(paths[action], action, payload)

    def proxy_settings(self, action, payload, *, timeout=None):
        return self._proxy(f"/api/settings/{action}", action, payload, timeout=timeout)

    def _proxy(self, path, action, payload, *, timeout=None):
        from sentry.net.http import connection_from_url
        from sentry.seer.signed_seer_api import make_signed_seer_api_request

        url = getattr(settings, "STOOPWATCH_URL", "")
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}):
            raise BackendUnavailable("STOOPWATCH_URL must be a service origin")
        try:
            response = make_signed_seer_api_request(
                connection_from_url(url), path, body=json_bytes(payload), retries=0,
                timeout=timeout if timeout is not None else getattr(settings, "STOOPWATCH_TIMEOUT", 30),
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

        if operation == "issue":
            details = get_issue_details(organization_id=group.project.organization_id, issue_id=str(group.id))
            return {**(details.dict() if details is not None else {}),
                    "issue_url": group.get_absolute_url(),
                    "organization_slug": group.organization.slug,
                    "project_id": group.project_id, "project_slug": group.project.slug,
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
