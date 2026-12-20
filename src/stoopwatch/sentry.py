"""Authenticated calls to the separately installed Sentry shim and stock SCM RPC."""

import hashlib
import hmac
import json
from typing import Any

import httpx

from .auth import body_signature, sign_headers, viewer_token
from .domain import Principal, Scope, StoopwatchError


def encoded(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


class SentryBridge:
    def __init__(self, base_url: str, secret: str, scm_secret: str, client: httpx.AsyncClient, activity=None, *, rpc_secret: str):
        self.base_url = base_url.rstrip("/")
        self.secret, self.scm_secret, self.client = secret, scm_secret, client
        self.activity = activity
        self.rpc_secret = rpc_secret
        self.timeout_seconds = client.timeout.read

    async def call(self, scope: Scope, principal: Principal, operation: str, **arguments: Any) -> Any:
        principal.assert_scope(scope)
        if operation not in {"authorize", "issue", "event", "repositories", "repository", "native_mirror"}:
            raise StoopwatchError("invalid_request", "Unknown Sentry evidence operation")
        body = encoded({"operation": operation, **arguments})
        path = f"/api/0/organizations/{scope.organization_id}/issues/{scope.group_id}/stoopwatch/bridge/"
        value = await self.request("POST", path, body, sign_headers(body, principal, self.secret))
        if operation == "authorize" and value.get("scope") != scope.model_dump():
            raise StoopwatchError("forbidden", "The issue no longer belongs to the authorized project")
        return value

    async def authorization(self, scope: Scope, principal: Principal, *, write: bool = False) -> dict:
        return await self.call(scope, principal, "authorize", **({"write": True} if write else {}))

    async def authorize(self, scope: Scope, principal: Principal, *, write: bool = False) -> None:
        await self.authorization(scope, principal, write=write)

    async def native_mirror_ready(self, scope: Scope, principal: Principal, run_id: int, run_uuid: str) -> bool:
        value = await self.call(scope, principal, "native_mirror", run_id=run_id, run_uuid=run_uuid)
        return value.get("ready") is True

    async def evidence_rpc(self, scope: Scope, principal: Principal, method: str, arguments: dict) -> Any:
        from .evidence import RPC_ARGUMENTS

        principal.assert_scope(scope)
        if method not in RPC_ARGUMENTS or set(arguments) - RPC_ARGUMENTS[method]:
            raise StoopwatchError("invalid_request", "Unknown Sentry evidence operation or arguments")
        if "issue_id" in RPC_ARGUMENTS[method] and arguments.get("issue_id") != str(scope.group_id):
            raise StoopwatchError("forbidden", "Evidence must belong to the current issue")
        # The stock public endpoint derives current user/project access from this
        # native viewer context. No generic internal RPC or service-only access.
        headers = {"Content-Type": "application/json", "X-Viewer-Context": viewer_token(principal, self.secret),
                   "X-Seer-Referrer": "stoopwatch.hunch"}
        return await self.request("POST", f"/api/0/organizations/{scope.organization_id}/seer-rpc/{method}/",
                                  encoded({"args": arguments}), headers)

    async def authorize_evidence_projects(self, scope: Scope, principal: Principal, project_ids) -> None:
        principal.assert_scope(scope)
        for project_id in sorted(set(project_ids)):
            if type(project_id) is not int or project_id <= 0:
                raise StoopwatchError("invalid_request", "Stored Sentry evidence has an invalid project identity")
            if project_id == scope.project_id:
                continue
            # This stock project-scoped RPC checks organization ownership and
            # current viewer access before it resolves the method. Its small
            # response is discarded; this is authorization, not agent evidence.
            value = await self.evidence_rpc(scope, principal, "get_project_members", {"project_id": project_id, "limit": 1})
            if value is None:
                raise StoopwatchError("forbidden", "A project used by this investigation is no longer accessible")

    async def native_callback(self, principal: Principal, method: str, arguments: dict) -> None:
        if method not in {"deliver_feature_result", "call_on_completion_hook"}:
            raise StoopwatchError("invalid_request", "Unknown native completion callback")
        if arguments.get("organization_id") != principal.organization_id:
            raise StoopwatchError("forbidden", "The callback organization does not match the initiating user")
        body = encoded({"args": arguments})
        headers = sign_headers(body, principal, self.secret)
        headers["Authorization"] = body_signature(body, self.rpc_secret)
        await self.request("POST", f"/api/0/internal/seer-rpc/{method}/", body, headers, empty_ok=True)

    async def authorize_settings(self, principal: Principal, organization_id: int, *,
                                 project_id: int | None = None, write: bool = False) -> None:
        _ = principal.actor.user_id
        if principal.organization_id != organization_id or (
            project_id is not None and principal.project_id is not None and principal.project_id != project_id
        ):
            raise StoopwatchError("forbidden", "The requested settings scope does not match the caller")
        expected = {"organization_id": organization_id}
        if project_id is not None:
            path = f"/api/0/projects/{organization_id}/{project_id}/stoopwatch/settings/bridge/"
            expected["project_id"] = project_id
        else:
            path = f"/api/0/organizations/{organization_id}/stoopwatch/settings/bridge/"
        body = encoded({"operation": "authorize", "write": write})
        value = await self.request("POST", path, body, sign_headers(body, principal, self.secret))
        if not isinstance(value, dict) or any(type(value.get(key)) is not int or value[key] != identifier
                                              for key, identifier in expected.items()):
            raise StoopwatchError("forbidden", "Sentry returned a different settings scope")

    async def repository(self, scope: Scope, principal: Principal, repository_id: int) -> dict[str, Any]:
        return await self.call(scope, principal, "repository", repository_id=repository_id)

    async def scm(self, scope: Scope, principal: Principal, repository_id: int,
                  action: dict[str, Any] | None = None) -> Any:
        if action is not None and (not isinstance(action, dict) or action.get("method") != "GET"):
            raise StoopwatchError("forbidden", "Stoopwatch SCM access is read-only")
        await self.repository(scope, principal, repository_id)
        body = encoded({"type": "action", "data": action}) if action is not None else None
        signed = body if body is not None else f"{scope.organization_id}{repository_id}".encode()
        signature = "rpcsignature rpc0:" + hmac.new(self.scm_secret.encode(), signed, hashlib.sha256).hexdigest()
        headers = {"Authorization": signature, "Content-Type": "application/json",
                   "X-Organization-Id": str(scope.organization_id), "X-Repository-Id": str(repository_id),
                   "X-Referrer": "stoopwatch", "X-Credentials-Set": "installation"}
        return await self.request("POST" if action else "GET", "/api/0/internal/scm-rpc/", body, headers)

    async def request(self, method: str, path: str, body: bytes | None,
                      headers: dict[str, str], *, empty_ok: bool = False) -> Any:
        status = None
        try:
            response = await self.client.request(method, self.base_url + path, content=body, headers=headers,
                                                 follow_redirects=False)
            status = response.status_code
            if response.status_code in (401, 403):
                raise StoopwatchError("forbidden", "Sentry refused the current operation")
            if response.status_code == 404:
                raise StoopwatchError("not_found", "The requested Sentry resource was not found")
            response.raise_for_status()
            if empty_ok and not response.content:
                return None
            return response.json()
        except (httpx.HTTPError, ValueError, StoopwatchError) as exc:
            error = exc if isinstance(exc, StoopwatchError) else StoopwatchError(
                "sentry_unavailable", "Sentry request failed")
            error.details = {"http_status": status}
            if self.activity:
                self.activity.failure("scm_rpc_failed" if path.startswith("/api/0/internal/scm") else "sentry_request_failed", error)
            raise error from None
