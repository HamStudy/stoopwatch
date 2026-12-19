"""Exact-byte authenticated HTTP ingress and application lifecycle."""

import asyncio
import re
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from uuid import UUID

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import Field, StrictInt, ValidationError

from .activity import Activity
from .auth import verify_headers
from .capabilities import Capabilities
from .capabilities.hunch import DEFINITION
from .capabilities.hunch.workflow import Workflow
from .config import ModelOptions, Settings, resolve_secret
from .configuration import REQUESTS, Configuration
from .domain import Scope, StageRequest, StoopwatchError, StrictModel
from .providers import provider_catalog
from .scm import GitSigner
from .sentry import SentryBridge
from .store import Store
from .worker import Worker


class StateRequest(StrictModel):
    scope: Scope
    run_id: StrictInt = Field(gt=0)


class CancelRequest(StateRequest):
    request_id: UUID
    expected_revision: StrictInt = Field(ge=0)


class Services:
    def __init__(self, settings: Settings, secret_base=None):
        self.settings, self.secret_base = settings, secret_base
        def secret(reference):
            return resolve_secret(reference, secret_base).get_secret_value()
        self.secrets = [secret(reference) for reference in settings.sentry.signing_secrets]
        self.activity = Activity(dsn=secret(settings.error_dsn) if settings.error_dsn else None,
                                 environment=settings.environment, release=settings.release)
        self.client = httpx.AsyncClient(timeout=settings.sentry.timeout_seconds,
                                       follow_redirects=False, trust_env=False)
        self.store = Store(secret(settings.database), {DEFINITION.name: DEFINITION},
                           worker_concurrency=settings.worker_concurrency)
        self.configuration = Configuration(settings, self.store, secret_base=secret_base)
        self.bridge = SentryBridge(settings.sentry.base_url, self.secrets[0],
                                   secret(settings.sentry.scm_rpc_secret), self.client, self.activity)
        self.signer = GitSigner(secret(settings.sentry.git_private_key))
        self.workflow = Capabilities({DEFINITION.name: Workflow(settings, self.store, self.bridge, self.signer,
            self.activity, secret_base=secret_base, configuration=self.configuration)})
        self.worker = Worker(settings, self.store, self.workflow, self.activity)

    async def read_run(self, scope, principal, run_id):
        await self.configuration.project(scope)
        principal.assert_scope(scope)
        await self.bridge.authorize(scope, principal)
        run = await self.store.read(scope, run_id)
        await self.workflow.authorize_artifacts(scope, principal, run)
        return run

    async def open(self):
        try:
            await self.store.open()
        except Exception as error:
            self.activity.failure("service_startup_failed", error)
            raise StoopwatchError("startup_failed", "Service startup failed; inspect the structured service logs") from None
        self.worker.start()
        self.activity.emit("service_ready")

    async def close(self):
        await self.worker.close()
        await self.store.close()
        await self.client.aclose()
        self.activity.close()


def create_app(settings: Settings, secret_base=None, *, services=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        app.state.services = services or Services(settings, secret_base)
        try:
            await app.state.services.open()
            yield
        finally:
            await app.state.services.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def field_errors(error):
        known = {"organization_id", "project_id", "name", "expected_revision", "profile", "credentials", "api_key",
                 "clear_credentials", "confirm_billable", "timeout_seconds", "max_iterations", "settings"}
        known.update(ModelOptions.model_fields)
        for provider in provider_catalog():
            for field in [*provider["option_fields"], *provider["setting_fields"],
                          *(field for mode in provider["auth_modes"] for field in mode["fields"])]:
                known.add(field["name"])

        def location(parts, *, profile_field=False):
            parts = [str(part) if isinstance(part, int) or part in known else "field" for part in parts]
            if profile_field and parts and parts[0] in ModelOptions.model_fields and parts[0] not in {"credentials", "api_key", "profile"}:
                parts.insert(0, "profile")
            return ".".join(parts) or "request"

        if isinstance(error, ValidationError):
            messages = {"missing": "This field is required.", "extra_forbidden": "This field is not supported.",
                        "string_type": "Enter a text value.", "int_type": "Enter a whole number.",
                        "greater_than": "Enter a positive value.", "greater_than_equal": "Enter a nonnegative value.",
                        "literal_error": "Choose a supported value.", "string_pattern_mismatch": "Use a valid name."}
            return {location(item["loc"]): messages.get(item["type"], "Check this field's value.")
                    for item in error.errors(include_url=False, include_context=False, include_input=False)}
        return {location(key.split("."), profile_field=True): value for key, value in getattr(error, "details", {}).get("field_errors", {}).items()}

    def error_details(error):
        details = getattr(error, "details", {})
        safe = {}
        if type(details.get("http_status")) is int:
            safe["http_status"] = details["http_status"]
        for key in ("exception_type", "finish_reason"):
            if isinstance(details.get(key), str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", details[key]):
                safe[key] = details[key]
        return safe

    expected_probe_errors = {"model_http_error", "model_response_error", "model_truncated", "model_policy_refusal",
        "model_context_window_exceeded", "model_connection_error", "model_admission", "agent_interrupted",
        "agent_timeout", "budget_exhausted", "invalid_report"}

    def failure(service, error, *, reported=False, probe=False):
        fields = field_errors(error)
        if isinstance(error, ValidationError):
            return JSONResponse({"error": "invalid_request", "message": "Check the highlighted fields.",
                                 "field_errors": fields}, status_code=400)
        if isinstance(error, StoopwatchError):
            status = {"unauthorized": 401, "forbidden": 403, "not_found": 404, "conflict": 409,
                      "invalid_request": 400, "repository_changed": 409, "sentry_unavailable": 502,
                      "settings_encryption_unavailable": 503, "cancelled": 499}.get(error.kind, 500)
            if fields:
                status = 400
            elif probe and error.kind in expected_probe_errors:
                status = 422
            if status >= 500 and error.kind != "settings_encryption_unavailable" and not reported:
                service.activity.failure("request_failed", error)
            result = {"error": "invalid_request" if fields else error.kind, "message": error.safe_message}
            if fields:
                result["field_errors"] = fields
            if details := error_details(error):
                result["details"] = details
            return JSONResponse(result, status_code=status)
        if not reported:
            service.activity.failure("request_failed", error)
        return JSONResponse({"error": "internal_error", "message": "Unexpected service error"}, status_code=500)

    async def wait_for_probe(request, operation):
        # The complete body has already been read. Checking disconnection before
        # that point could consume an ASGI body frame.
        async def disconnected():
            while not await request.is_disconnected():  # noqa: ASYNC110 - ASGI exposes a polling disconnect check
                await asyncio.sleep(0.1)
        task = asyncio.create_task(operation)
        watcher = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return await task
            raise StoopwatchError("cancelled", "The model check connection was closed")
        finally:
            task.cancel()
            watcher.cancel()
            await asyncio.gather(task, watcher, return_exceptions=True)

    @app.post("/api/settings/{action}")
    async def configuration(action: str, request: Request):
        service = request.app.state.services
        started, probe_context = None, {}
        try:
            contract = REQUESTS.get(action)
            if contract is None:
                raise StoopwatchError("not_found", "Unknown settings operation")
            body = await request.body()
            principal = verify_headers(body, request.headers, service.secrets)
            payload = contract.model_validate_json(body)
            operation = service.configuration.handle(action, payload, principal, service.bridge)
            if action == "profile_test":
                started = time.monotonic()
                probe_context = {"organization_id": payload.organization_id, "actor_user_id": principal.actor.user_id,
                                 "profile": payload.name or "unsaved",
                                 **({"provider": payload.profile.provider} if payload.profile is not None else {})}
                service.activity.emit("model_profile_test_started", **probe_context)
                try:
                    async with asyncio.timeout(payload.timeout_seconds):
                        result = await wait_for_probe(request, operation)
                except TimeoutError:
                    raise StoopwatchError("agent_timeout", "The model check exceeded its configured time limit") from None
                if result.get("capabilities", {}).get("provider"):
                    probe_context["provider"] = result["capabilities"]["provider"]
                service.activity.emit("model_profile_test_passed", **probe_context,
                    duration_ms=result["duration_ms"], **result.get("usage", {}))
            else:
                result = await operation
            if action in {"project_save", "profile_save", "profile_delete"}:
                revision = (result["revision"] if action == "project_save" else result["profile"]["revision"]
                            if action == "profile_save" else payload.expected_revision)
                service.activity.emit("settings_" + action, organization_id=payload.organization_id,
                    actor_user_id=principal.actor.user_id, settings_revision=revision,
                    **({"project_id": payload.project_id} if action == "project_save" else {"profile": payload.name}))
            return result
        except asyncio.CancelledError:
            if started is not None:
                service.activity.emit("model_profile_test_cancelled", "warn", **probe_context,
                    duration_ms=round((time.monotonic() - started) * 1000))
            raise
        except Exception as error:
            if started is not None:
                fields = {**probe_context, "duration_ms": round((time.monotonic() - started) * 1000)}
                if isinstance(error, StoopwatchError) and (error.kind in expected_probe_errors or
                        error.kind in {"forbidden", "unauthorized", "conflict", "cancelled", "invalid_request", "settings_encryption_unavailable"}
                        or field_errors(error)):
                    service.activity.emit("model_profile_test_cancelled" if error.kind == "cancelled" else
                        "model_profile_test_failed", "warn", **fields, error_kind=error.kind,
                        reason=error.safe_message, **error_details(error))
                else:
                    service.activity.failure("model_profile_test_failed", error, **fields)
            return failure(service, error, reported=started is not None, probe=action == "profile_test")

    @app.get("/health/live")
    async def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready(request: Request):
        try:
            async with request.app.state.services.store.pool.connection() as connection:
                await connection.execute("SELECT 1")
            return {"status": "ready"}
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)

    @app.post("/api/runs/{action}")
    async def runs(action: str, request: Request):
        service = request.app.state.services
        try:
            if action not in {"start", "continue", "state", "cancel", "brief"}:
                raise StoopwatchError("not_found", "Unknown operation")
            body = await request.body()
            principal = verify_headers(body, request.headers, service.secrets)
            contract = StateRequest if action in {"state", "brief"} else CancelRequest if action == "cancel" else StageRequest
            payload = contract.model_validate_json(body)
            principal.assert_scope(payload.scope)
            # Disabling Hunch must not strand an already-running model/MCP
            # request. Cancellation still requires current Sentry access below.
            if action != "cancel":
                await service.configuration.project(payload.scope)
            if action in {"state", "brief"}:
                run = await service.read_run(payload.scope, principal, payload.run_id)
                return service.workflow.export(run) if action == "brief" else {"run": run}
            await service.bridge.authorize(payload.scope, principal)
            if action in {"start", "continue"}:
                if (action == "start") != (payload.run_id is None):
                    raise StoopwatchError("invalid_request", "Start creates a run; continue requires an existing run")
                accepted = await service.store.submit(payload, principal)
                service.activity.emit("command_queued", **payload.scope.model_dump(), run_id=accepted.run_id,
                                      command_id=str(accepted.command_id), capability=payload.capability, stage=payload.stage)
                return {**asdict(accepted), "command_id": str(accepted.command_id)}
            receipt = await service.store.cancel(payload.scope, payload.run_id, principal, payload.expected_revision,
                                                 request_id=payload.request_id)
            service.activity.emit("cancel_requested", **payload.scope.model_dump(), run_id=payload.run_id)
            return receipt
        except Exception as error:
            return failure(service, error)

    return app
