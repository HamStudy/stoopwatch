"""Keep native SCM preferences usable without enabling unsupported automation.

Native serializers, repository resolution, persistence and auditing remain in
Sentry. These subclasses validate Hunch's capability boundary before delegating.
"""

from django.conf import settings
from django.urls import re_path
from rest_framework.exceptions import ParseError

from .security import object_body
from .views import SafeErrors

DISABLED_SETTINGS = {"agent": "seer", "scanner_automation": False, "automation_tuning": "off",
                     "pr_iteration": False, "auto_create_pr": False}
DISABLED_PREFERENCES = {"automated_run_stopping_point": None, "automation_handoff": None}


def validate_supported_settings(serializer, disabled, *, passthrough=()):
    """Use native case conversion and types; reject unknown or enabled capabilities."""
    initial = object_body(serializer.initial_data)
    unknown = set(initial) - set(serializer.fields)
    if unknown:
        raise ParseError("Unsupported native setting fields: " + ", ".join(sorted(unknown)))
    serializer.is_valid(raise_exception=True)
    unsupported = [field for field, value in serializer.validated_data.items()
                   if field not in passthrough and (field not in disabled or value != disabled[field])]
    if unsupported:
        raise ParseError("Hunch supports manual investigation and proposed-fix briefs; these automation settings "
                         "are unavailable: " + ", ".join(sorted(unsupported)))


def settings_response(response):
    if response.status_code != 200:
        return response

    def project(row):
        return {**row, "agent": "seer", "integrationId": None, "stoppingPoint": "off",
                "autoCreatePr": False, "automationTuning": "off", "scannerAutomation": False,
                "prIteration": False, "stoopwatch": {"provider": "hunch", "manualInvestigations": True,
                    "scheduledAutomation": False, "codeChanges": False, "pullRequests": False}}

    response.data = [project(row) for row in response.data] if isinstance(response.data, list) else project(response.data)
    response["Cache-Control"] = "private, no-store"
    return response


def preference_response(response):
    if response.status_code == 200:
        preference = response.data.get("preference")
        response.data = {**response.data, "preference": ({**preference, **DISABLED_PREFERENCES,
            "autofix_automation_tuning": "off"} if preference is not None else None)}
        response["Cache-Control"] = "private, no-store"
    return response


def build_native_settings_urlpatterns(host):
    if not getattr(settings, "STOOPWATCH_ENABLED", False):
        return []
    from sentry.seer.endpoints.project_seer_preferences import (
        ProjectSeerPreferencesEndpoint,
        ProjectSeerPreferencesSerializer,
    )
    from sentry.seer.endpoints.project_seer_settings import (
        LegacyBulkProjectSettingsUpdateSerializer,
        LegacyProjectSettingsUpdateSerializer,
        OrganizationSeerProjectSettingsEndpoint,
        ProjectSeerSettingsEndpoint,
    )

    class Preferences(SafeErrors, ProjectSeerPreferencesEndpoint):
        permission_classes = (host.project_settings_permission,)

        def get(self, request, project):
            host.authorize_project_settings(request, project)
            return preference_response(super().get(request, project))

        def post(self, request, project):
            host.authorize_project_settings(request, project, write=True)
            validate_supported_settings(ProjectSeerPreferencesSerializer(data=object_body(request.data),
                context={"organization": project.organization}), DISABLED_PREFERENCES, passthrough={"repositories"})
            return super().post(request, project)

    class ProjectSettings(SafeErrors, ProjectSeerSettingsEndpoint):
        permission_classes = (host.project_settings_permission,)

        def get(self, request, project):
            host.authorize_project_settings(request, project)
            return settings_response(super().get(request, project))

        def put(self, request, project):
            host.authorize_project_settings(request, project, write=True)
            # Validate against the native superset, then let the inherited write
            # apply the current native billing-tier schema and audit the change.
            validate_supported_settings(LegacyProjectSettingsUpdateSerializer(data=object_body(request.data),
                context={"organization": project.organization}), DISABLED_SETTINGS)
            return settings_response(super().put(request, project))

    class OrganizationSettings(SafeErrors, OrganizationSeerProjectSettingsEndpoint):
        permission_classes = (host.organization_permission,)

        def get(self, request, organization):
            host.authorize_organization_settings(request, organization)
            return settings_response(super().get(request, organization))

        def put(self, request, organization):
            host.authorize_organization_settings(request, organization, write=True)
            validate_supported_settings(LegacyBulkProjectSettingsUpdateSerializer(data=object_body(request.data),
                context={"organization": organization}), DISABLED_SETTINGS, passthrough={"query"})
            return settings_response(super().put(request, organization))

    project = r"^api/0/projects/(?P<organization_id_or_slug>[^/]+)/(?P<project_id_or_slug>[^/]+)/seer/"
    return [
        re_path(project + "preferences/$", host.decorate(Preferences).as_view(), name="stoopwatch-native-preferences"),
        re_path(project + "settings/$", host.decorate(ProjectSettings).as_view(), name="stoopwatch-native-project-config"),
        re_path(r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/seer/projects/$",
                host.decorate(OrganizationSettings).as_view(), name="stoopwatch-native-project-configs"),
    ]
