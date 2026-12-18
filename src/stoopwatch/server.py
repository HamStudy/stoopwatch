"""Exact-byte authenticated HTTP ingress and application lifecycle."""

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
from .config import Settings, resolve_secret
from .configuration import REQUESTS, Configuration
from .domain import Scope, StageRequest, StoopwatchError, StrictModel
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

    def failure(service, error):
        if isinstance(error, ValidationError):
            return JSONResponse({"error": "invalid_request", "message": "Invalid request fields"}, status_code=400)
        if isinstance(error, StoopwatchError):
            status = {"unauthorized": 401, "forbidden": 403, "not_found": 404, "conflict": 409,
                      "invalid_request": 400, "repository_changed": 409, "sentry_unavailable": 502,
                      "settings_encryption_unavailable": 503}.get(error.kind, 500)
            if status >= 500 and error.kind != "settings_encryption_unavailable":
                service.activity.failure("request_failed", error)
            return JSONResponse({"error": error.kind, "message": error.safe_message}, status_code=status)
        service.activity.failure("request_failed", error)
        return JSONResponse({"error": "internal_error", "message": "Unexpected service error"}, status_code=500)

    @app.post("/api/settings/{action}")
    async def configuration(action: str, request: Request):
        service = request.app.state.services
        try:
            contract = REQUESTS.get(action)
            if contract is None:
                raise StoopwatchError("not_found", "Unknown settings operation")
            body = await request.body()
            principal = verify_headers(body, request.headers, service.secrets)
            payload = contract.model_validate_json(body)
            result = await service.configuration.handle(action, payload, principal, service.bridge)
            if action in {"project_save", "profile_save", "profile_delete"}:
                revision = (result["revision"] if action == "project_save" else result["profile"]["revision"]
                            if action == "profile_save" else payload.expected_revision)
                service.activity.emit("settings_" + action, organization_id=payload.organization_id,
                    actor_user_id=principal.actor.user_id, settings_revision=revision,
                    **({"project_id": payload.project_id} if action == "project_save" else {"profile": payload.name}))
            return result
        except Exception as error:
            return failure(service, error)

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
