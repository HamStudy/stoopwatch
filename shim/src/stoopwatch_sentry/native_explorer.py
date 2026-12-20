"""Native Explorer routes for issue-scoped Hunch investigations and follow-ups."""

from uuid import UUID

from django.urls import re_path
from rest_framework.exceptions import NotFound, ParseError
from rest_framework.response import Response

from .native_dispatch import command_body, continuation_command, fetch_state, hunch_state, request_identity
from .permissions import ProjectInvestigationVisibility
from .security import integer, object_body, scope_for
from .views import SafeErrors, private_response


def chat_body(value):
    from sentry.seer.endpoints.organization_seer_agent_chat import SeerAgentChatSerializer

    serializer = SeerAgentChatSerializer(data=object_body(value))
    serializer.is_valid(raise_exception=True)
    result = dict(serializer.validated_data)
    if result.get("override_bash_mode_enabled") or result.get("ui_tools"):
        raise ParseError("Hunch investigates issues and proposes fixes; shell and browser actions are unavailable")
    if result.get("insert_index") is not None and result["insert_index"] < 0:
        raise ParseError("insert_index must be nonnegative")
    return result


def issue_from_context(host, request, organization, command):
    from sentry.models.group import Group

    location = command.get("page_location") or {}
    identifier = (location.get("params") or {}).get("groupId")
    if identifier is None:
        raise ParseError("Open a Sentry issue and ask Hunch from there, or continue a saved investigation. Hunch needs an issue to collect evidence.")
    try:
        group = Group.objects.select_related("project__organization").get(
            id=integer(identifier, "groupId"), project__organization_id=organization.id)
    except Group.DoesNotExist:
        raise NotFound("The issue was not found in this organization") from None
    host.authorize(request, group, write=True)
    return group


def run_mirror(host, request, organization, identifier, *, write=False):
    from sentry.auth.principal import acting_user_id
    from sentry.seer.endpoints.utils import resolve_seer_run
    from sentry.seer.models.run import SeerAgentRun

    try:
        key = {"run__uuid": UUID(str(identifier))}
    except (ValueError, TypeError, AttributeError):
        key = {"run__seer_run_state_id": integer(identifier, "run_id")}
    mirror = (SeerAgentRun.objects.filter(run__organization_id=organization.id, source="autofix",
        group__project__organization_id=organization.id, **key)
        .select_related("run", "group__project__organization").first())
    if mirror is None:
        raise NotFound("The investigation was not found in this organization")
    host.authorize(request, mirror.group, write=write)
    # Native ID resolution handles ownership and the outbox's pending/failed states.
    resolved = resolve_seer_run(identifier, organization, for_continue=write,
                                user_id=acting_user_id(request.user) if write else None)
    return resolved if isinstance(resolved, Response) else mirror


def instruction(command):
    parts = [command["query"]]
    for label, key in (("Question shown in Sentry", "chat_prompt"),
                       ("User-provided question context", "chat_prompt_context"),
                       ("User-provided page context; verify against current issue evidence", "on_page_context")):
        if command.get(key):
            parts.append(f"{label}:\n{command[key]}")
    return "\n\n".join(parts)


def chat_command(command, mirror, state, user_id):
    hunch = hunch_state(mirror.run, state, user_id)
    step = "solution" if hunch.get("report") else "root_cause"
    value = {"step": step, "run_id": mirror.run.seer_run_state_id,
             "user_context": instruction(command), "referrer": "api.web"}
    index = command.get("insert_index")
    if index is not None and index != len(state.blocks):
        if index >= len(state.blocks):
            raise ParseError("The selected conversation block is no longer present; refresh to retry")
        value.update(step=(state.blocks[index].message.metadata or {}).get("step"), insert_index=index)
    return continuation_command(command_body(value), mirror.run, state, user_id)


def runs_query(query, organization, user_id, project_ids):
    from sentry.api.event_search import SearchFilter, parse_search_query
    from sentry.seer.models.run import SeerRun
    from sentry.seer.runs_search import apply_filters, search_config

    filters = parse_search_query(query, config=search_config)
    # Explorer's history asks for type:explorer. Hunch conversations are native
    # Autofix feature runs; use the same search semantics without falsifying type.
    filters = [token for token in filters if not (isinstance(token, SearchFilter)
        and token.key.name == "type" and token.operator == "=" and token.value.value == "explorer")]
    queryset = SeerRun.objects.filter(organization=organization, agent__source="autofix",
                                     agent__project_id__in=project_ids, agent__group__isnull=False)
    return apply_filters(queryset, filters, user_id)


def build_explorer_urlpatterns(host):
    class Permission(host.organization_permission):
        scope_map = {"GET": ["org:read"], "POST": ["org:read"]}

    class Base(SafeErrors, host.organization_endpoint):
        permission_classes = (Permission, ProjectInvestigationVisibility)

    class Chat(Base):
        def get(self, request, organization, run_id=None):
            from sentry.auth.principal import acting_user_id

            host.authorize_organization_settings(request, organization)
            if run_id is None:
                return private_response({"session": None}, 404)
            mirror = run_mirror(host, request, organization, run_id)
            if isinstance(mirror, Response):
                return private_response(mirror.data, mirror.status_code)
            state = fetch_state(mirror.group, mirror.run, acting_user_id(request.user))
            return private_response({"session": state.dict(), "sentry_run_id": str(mirror.run.uuid), "feature_id": "autofix"})

        def post(self, request, organization, run_id=None):
            from sentry.auth.principal import acting_user_id

            host.authorize_organization_settings(request, organization)
            command = chat_body(request.data)
            if run_id is None:
                group = issue_from_context(host, request, organization, command)
                value = {"step": "root_cause", "user_context": instruction(command), "referrer": "api.web",
                         "stopping_point": "solution"}
            else:
                mirror = run_mirror(host, request, organization, run_id, write=True)
                if isinstance(mirror, Response):
                    return private_response(mirror.data, mirror.status_code)
                group = mirror.group
                user_id = acting_user_id(request.user)
                state = fetch_state(group, mirror.run, user_id)
                value = chat_command(command, mirror, state, user_id)
                if isinstance(value, Response):
                    return private_response(value.data, value.status_code)
            result, status = host.native_dispatch(request, group, value)
            return private_response(result, status)

    class Update(Base):
        def post(self, request, organization, run_id):
            from sentry.auth.principal import acting_user_id

            host.authorize_organization_settings(request, organization)
            value = object_body(request.data)
            if value.get("payload") != {"type": "interrupt"}:
                raise ParseError("Hunch supports stopping this investigation; code, pull-request and approval updates are unavailable")
            mirror = run_mirror(host, request, organization, run_id, write=True)
            if isinstance(mirror, Response):
                return private_response(mirror.data, mirror.status_code)
            user_id = acting_user_id(request.user)
            state = fetch_state(mirror.group, mirror.run, user_id)
            hunch = hunch_state(mirror.run, state, user_id)
            if state.status != "processing":
                return private_response({"run_id": mirror.run.seer_run_state_id, "sentry_run_id": str(mirror.run.uuid)}, 202)
            result, status = host.proxy_native("update", {**scope_for(mirror.group), "run_id": mirror.run.seer_run_state_id,
                "sentry_run_id": str(mirror.run.uuid),
                "payload": {"type": "stop", "request_id": request_identity(mirror.run, {"operation": "stop",
                    "revision": hunch["revision"], "user_id": user_id}), "expected_revision": hunch["revision"]}})
            return private_response({**result, "run_id": mirror.run.seer_run_state_id, "sentry_run_id": str(mirror.run.uuid)},
                                    202 if status == 200 else status)

    class Runs(Base):
        def get(self, request, organization):
            from sentry.api.paginator import OffsetPaginator
            from sentry.api.serializers import serialize
            from sentry.api.serializers.models.seer_run import SeerRunSerializer
            from sentry.api.utils import get_date_range_from_params
            from sentry.auth.principal import acting_user_id
            from sentry.exceptions import InvalidSearchQuery

            host.authorize_organization_settings(request, organization)
            if request.GET.getlist("expand") or request.GET.getlist("question"):
                raise ParseError("Hunch run history does not run additional models to answer search questions")
            project_ids = [project.id for project in self.get_projects(request, organization, include_all_accessible=True)
                           if request.access.has_any_project_scope(project, ["event:read", "event:write", "event:admin"])]
            try:
                queryset = runs_query(request.GET.get("query", ""), organization, acting_user_id(request.user), project_ids)
            except InvalidSearchQuery as error:
                raise ParseError(str(error)) from None
            start, end = get_date_range_from_params(request.GET, optional=True)
            if start is not None:
                queryset = queryset.filter(last_triggered_at__gte=start)
            if end is not None:
                queryset = queryset.filter(last_triggered_at__lte=end)
            response = self.paginate(request=request, queryset=queryset, order_by="-last_triggered_at",
                on_results=lambda runs: serialize(runs, request.user, SeerRunSerializer()), paginator_cls=OffsetPaginator)
            response["Cache-Control"] = "private, no-store"
            return response

    prefix = r"^api/0/organizations/(?P<organization_id_or_slug>[^/]+)/seer/"
    return [
        re_path(prefix + r"explorer-chat/$", host.decorate(Chat).as_view(), name="stoopwatch-explorer-chat-new"),
        re_path(prefix + r"explorer-chat/(?P<run_id>[^/]+)/$", host.decorate(Chat).as_view(), name="stoopwatch-explorer-chat"),
        re_path(prefix + r"explorer-update/(?P<run_id>[^/]+)/$", host.decorate(Update).as_view(), name="stoopwatch-explorer-update"),
        re_path(prefix + r"runs/$", host.decorate(Runs).as_view(), name="stoopwatch-explorer-runs"),
    ]
