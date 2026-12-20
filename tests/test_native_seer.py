"""Native protocol contracts and PostgreSQL-backed admission/delivery boundaries."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from database_fixtures import database as database
from psycopg import AsyncConnection

from stoopwatch.activity import Activity
from stoopwatch.auth import sign_headers
from stoopwatch.capabilities.hunch import DEFINITION
from stoopwatch.config import ModelOptions
from stoopwatch.domain import Accepted, Actor, Principal, Scope, StageRequest, StoopwatchError
from stoopwatch.native_delivery import NativeDelivery
from stoopwatch.native_seer import HOOK, FeatureRequest, NativeSeer, project_state
from stoopwatch.server import create_app
from stoopwatch.store import Store
from stoopwatch.worker import Worker

SCOPE = Scope(organization_id=41, project_id=59, group_id=71)
PRINCIPAL = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)
SECRET = "native-protocol-test-secret" * 3
NATIVE = {"feature_id": "autofix", "step": "root_cause", "run_uuid": str(uuid4()), "hook": {"module_path": HOOK, "call_on_failure": True}}
REPORT = {"status": "ready", "summary": "Observed failure", "diagnosis": "Evidence-based cause",
          "reproduction_steps": ["Reproduce the failure"], "proposed_fix": ["Proposed change"]}


def feature(**overrides):
    reference = str(uuid4())
    return {"feature_id": "autofix", "ref": reference, "external_idempotency_key": reference,
            "referrer": "issue_details", "payload": {"group_id": 71, "project_id": 59, "step": "root_cause",
            "short_id": "TEST-1", "title": "Private title", "culprit": "private function",
            "on_completion_hook": NATIVE["hook"], "step_args": {}, **overrides}}


def service():
    value = SimpleNamespace(open=AsyncMock(), close=AsyncMock(), secrets=[SECRET],
        configuration=SimpleNamespace(project=AsyncMock(return_value=SimpleNamespace(profile="fixture", stage_profiles={}))),
        bridge=SimpleNamespace(authorize=AsyncMock(), authorization=AsyncMock(return_value={"can_write": True})),
        store=SimpleNamespace(submit=AsyncMock(return_value=Accepted(1, uuid4(), 1)),
            read=AsyncMock(), cancel=AsyncMock(), native=SimpleNamespace(scope=AsyncMock(return_value=SCOPE),
                reference=AsyncMock(return_value=NATIVE["run_uuid"]))),
        workflow=SimpleNamespace(authorize_artifacts=AsyncMock(), export=lambda run: run["artifacts"][run["completed_stage"]]["brief"]),
        activity=Activity(stream=io.StringIO()))
    value.native = NativeSeer(value)
    return value


async def post(client, path, value, principal=PRINCIPAL):
    body = json.dumps(value).encode()
    return await client.post("/v1/automation/" + path, content=body, headers=sign_headers(body, principal, SECRET))


async def test_native_start_exact_bytes_identity_current_access_and_no_legacy_api():
    services = service()
    app = create_app(None, services=services)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        request = feature(step_args={"repo_pins": {"group/repository": {
            "sha": "a" * 40, "branch": "untrusted-branch", "base_sha": "a" * 40}}})
        response = await post(client, "agent/feature/run", request)
        assert response.status_code == 200 and response.json() == {"run_id": 1}
        admitted, actor = services.store.submit.call_args.args
        assert admitted.scope == SCOPE and admitted.stage == "investigate" and actor == PRINCIPAL
        assert admitted.request_id.hex == request["ref"].replace("-", "")
        services.bridge.authorize.assert_awaited_once_with(SCOPE, PRINCIPAL, write=True)
        assert "Private title" not in services.activity.stream.getvalue()
        body = json.dumps(request).encode()
        assert (await client.post("/v1/automation/agent/feature/run", content=body+b" ",
                                 headers=sign_headers(body, PRINCIPAL, SECRET))).status_code == 401
        assert (await post(client, "agent/feature/run", feature(project_id=60))).status_code == 403
        services.bridge.authorize.side_effect = StoopwatchError("forbidden", "Access revoked")
        assert (await post(client, "agent/feature/run", request)).status_code == 403
        services.store.submit.assert_awaited_once()
        assert (await client.post("/api/runs/start", json={})).status_code == 404


@pytest.mark.parametrize("step", ["open_pr", "pr_iteration"])
async def test_unsupported_stages_are_explicit_and_never_queued(step):
    services = service()
    with pytest.raises(StoopwatchError, match="code changes") as error:
        await services.native.start(FeatureRequest.model_validate(feature(step=step)), PRINCIPAL)
    assert error.value.kind == "unsupported"
    services.store.submit.assert_not_awaited()


@pytest.mark.parametrize("stopping_point", ["code_changes", "open_pr"])
async def test_unsupported_pipeline_stopping_points_are_never_queued(stopping_point):
    services = service()
    with pytest.raises(StoopwatchError, match="stops at investigation"):
        await services.native.start(FeatureRequest.model_validate(feature(stopping_point=stopping_point)), PRINCIPAL)
    services.store.submit.assert_not_awaited()


@pytest.mark.parametrize("context,stage", [(None, "handoff"), ("Check the edge case", "refine")])
async def test_native_code_action_prepares_handoff_or_refines_user_feedback(context, stage):
    services = service()
    request = FeatureRequest.model_validate(feature(step="code_changes", stopping_point="code_changes",
        existing_run_id=1, hunch_request_id=str(uuid4()), hunch_expected_revision=2, user_context=context))
    await services.native.start(request, PRINCIPAL)
    admitted = services.store.submit.call_args.args[0]
    assert admitted.stage == stage and admitted.instruction == context
    assert services.store.submit.call_args.kwargs["native"]["stopping_point"] == "code_changes"


def test_native_handoff_contains_exact_brief_and_no_claimed_code_or_pr():
    run = {"id": 19, "sentry_run_id": NATIVE["run_uuid"], "scope": SCOPE.model_dump(), "revision": 4, "status": "completed", "owner_user_id": 73,
        "current_stage": "handoff", "completed_stage": "handoff", "updated_at": "2026-12-19T00:00:00Z",
        "commands": [], "artifacts": {"handoff": {"report": REPORT, "brief": {"content": "markdown"},
            "context": {"organization_slug": "example"}}}}
    state = project_state(run, PRINCIPAL, can_write=True)
    assert state["metadata"]["stopping_point"] == "code_changes"
    assert not state["repo_pr_states"]
    assert state["blocks"][0]["artifacts"][0]["key"] == "hunch_handoff"
    assert "has not edited source" in state["blocks"][-1]["message"]["content"]
    assert "**Hunch tools**" in state["blocks"][-1]["message"]["content"]
    assert "**Download hunch.md**" in state["blocks"][-1]["message"]["content"]


async def test_handoff_reuses_authorized_brief_without_model_or_scratch(store, tmp_path):
    from test_contracts import configuration

    from stoopwatch.capabilities.hunch.workflow import Workflow

    root = await store.submit(stage(), PRINCIPAL)
    job = await store.claim("fixture", 60)
    brief = {"filename": "hunch.md", "media_type": "text/markdown; charset=utf-8", "content": "# Existing findings"}
    await store.complete(job, {"report": REPORT, "brief": brief, "repositories": [], "usage": {"model_calls": 2}})
    previous = await store.read(SCOPE, root.run_id)
    await store.submit(StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage="handoff",
        run_id=root.run_id, expected_revision=previous["revision"]), PRINCIPAL)
    job = await store.claim("fixture", 60)
    bridge = SimpleNamespace(authorize=AsyncMock(), call=AsyncMock(return_value={"repositories": []}))
    runner = SimpleNamespace(run=AsyncMock(side_effect=AssertionError("No model for handoff")))
    settings = configuration().model_copy(update={"work_root": tmp_path / "unused"})
    workflow = Workflow(settings, store, bridge, None, Activity(stream=io.StringIO()), runner=runner)
    result, checkpoint = await workflow.run(job)
    await store.complete(job, result, checkpoint)
    current = await store.read(SCOPE, root.run_id)
    assert workflow.export(current) == brief
    assert result["usage"] == {} and result["handoff"] is True
    runner.run.assert_not_awaited()
    bridge.authorize.assert_awaited_once_with(SCOPE, PRINCIPAL)
    bridge.call.assert_awaited_once_with(SCOPE, PRINCIPAL, "repositories")
    assert not settings.work_root.exists()


async def test_requested_solution_uses_one_completed_report_and_persists_native_stop(store):
    services = service()
    services.store = store
    request = FeatureRequest.model_validate(feature(stopping_point="solution"))
    accepted = await services.native.start(request, PRINCIPAL)
    job = await store.claim("fixture", 60)
    await store.complete(job, {"report": REPORT, "brief": {"content": "validated brief"}})
    run = await store.read(SCOPE, accepted["run_id"])
    assert run["native_stopping_point"] == "solution" and len(run["commands"]) == 1
    projected = project_state({**run, "sentry_run_id": str(request.ref)}, PRINCIPAL, can_write=True)
    artifacts = {item["key"]: item["data"] for block in projected["blocks"] for item in block["artifacts"]}
    assert artifacts["root_cause"]["cause"] == REPORT["diagnosis"]
    assert artifacts["solution"]["steps"] == [{"title": "Step 1", "description": "Proposed change"}]
    assert projected["metadata"]["hunch"]["completed_stage"] == "investigate"
    assert projected["metadata"]["stopping_point"] == "solution"
    assert projected["blocks"][-1]["message"]["metadata"]["step"] == "solution"
    assert not projected["repo_pr_states"] and await store.claim("unexpected", 60) is None


def test_projection_uses_preserved_artifact_and_truthful_native_report_shapes():
    run = {"id": 1, "sentry_run_id": NATIVE["run_uuid"], "scope": SCOPE.model_dump(), "revision": 4, "status": "completed", "owner_user_id": 73,
        "current_stage": "investigate", "completed_stage": "investigate", "updated_at": "2026-12-19T00:00:00Z",
        "commands": [], "artifacts": {"investigate": {"report": REPORT, "brief": {"content": "markdown"}}}}
    result = project_state(run, PRINCIPAL, can_write=True)
    assert "stoopwatch" not in result
    artifacts = {item["key"]: item["data"] for block in result["blocks"] for item in block["artifacts"]}
    assert result["metadata"]["hunch"]["can_refine"] and result["metadata"]["hunch"]["report"] == REPORT
    assert result["metadata"]["sentry_run_id"] == NATIVE["run_uuid"]
    assert "hunch" not in artifacts
    assert artifacts["root_cause"]["reproduction_steps"] == REPORT["reproduction_steps"]
    assert artifacts["root_cause"]["five_whys"] == []
    assert "solution" not in artifacts and not result["repo_pr_states"]
    assert result["metadata"]["stopping_point"] == "root_cause"
    assert not project_state(run, PRINCIPAL, can_write=False)["metadata"]["hunch"]["can_refine"]
    run["native_delivery_pending"] = True
    assert not project_state(run, PRINCIPAL, can_write=True)["metadata"]["hunch"]["can_refine"]
    run.update(current_stage="refine", completed_stage="refine", native_delivery_pending=False)
    run["artifacts"]["refine"] = {"report": REPORT, "brief": {"content": "refined markdown"}}
    result = project_state(run, PRINCIPAL, can_write=True)
    assert result["metadata"]["stopping_point"] == "solution"
    assert result["blocks"][1]["artifacts"][0]["data"]["steps"] == [{"title": "Step 1", "description": "Proposed change"}]


@pytest.mark.parametrize("stage,step,previous", [
    ("investigate", "root_cause", []),
    ("refine", "solution", ["root_cause"]),
    ("handoff", "code_changes", ["root_cause", "solution"]),
])
def test_active_reruns_preserve_owned_brief_without_completing_native_section(stage, step, previous):
    result = {"report": REPORT, "brief": {"content": "Previous completed brief"}}
    run = {"id": 7, "sentry_run_id": NATIVE["run_uuid"], "scope": SCOPE.model_dump(),
           "revision": 5, "status": "running", "owner_user_id": 73, "current_stage": stage,
           "completed_stage": "investigate" if stage == "refine" else "refine" if stage == "handoff" else "handoff",
           "native_stopping_point": step, "updated_at": "2026-12-19T00:00:00Z", "commands": [],
           "artifacts": {name: result for name in ("investigate", "refine", "handoff")}}
    state = project_state(run, PRINCIPAL, can_write=True)
    assert [block["message"]["metadata"]["step"] for block in state["blocks"]] == [*previous, step]
    current = state["blocks"][-1]
    assert current["loading"] and current["message"]["content"] == "Thinking..."
    assert current["artifacts"] == [] and state["status"] == "processing"
    assert state["metadata"]["hunch"]["brief_available"]
    assert state["metadata"]["hunch"]["report"] == REPORT
    assert not any(item["key"] == "hunch" for block in state["blocks"] for item in block["artifacts"])


async def test_missing_native_reference_never_exposes_saved_state():
    services = service()
    services.store.native.reference.side_effect = StoopwatchError("not_found", "Reference missing")
    app = create_app(None, services=services)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        response = await post(client, "explorer/state", {"organization_id": 41, "run_id": 1})
    assert response.status_code == 404
    services.store.read.assert_not_awaited()
    services.workflow.authorize_artifacts.assert_not_awaited()


async def test_current_read_access_precedes_saved_report_and_brief_scope_is_exact():
    services = service()
    services.store.read.return_value = {"scope": SCOPE.model_dump()}
    services.bridge.authorization.side_effect = StoopwatchError("forbidden", "Access revoked")
    app = create_app(None, services=services)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        response = await post(client, "explorer/state", {"organization_id": 41, "run_id": 1})
        assert response.status_code == 403
        services.store.read.assert_not_awaited()
        services.bridge.authorization.side_effect = None
        response = await post(client, "explorer/brief", {**SCOPE.model_dump(), "group_id": 72, "run_id": 1,
                                                       "sentry_run_id": NATIVE["run_uuid"]})
        assert response.status_code == 404


async def test_setup_checks_credentials_and_detected_capacities_without_running_a_model():
    services = service()
    profile = ModelOptions(provider="openai", model="fixture-model")
    services.configuration.model = AsyncMock(return_value=(profile, {"api_key": "fixture-only"}))
    services.configuration._capabilities = AsyncMock(side_effect=StoopwatchError("model_metadata", "Unknown capacity"))
    result = await services.native.setup(SCOPE, PRINCIPAL)
    assert not result["ready"] and result["problems"][0]["code"] == "model_metadata"
    services.configuration._capabilities.assert_awaited_once_with(profile)
    services.configuration._capabilities.side_effect = None
    assert (await services.native.setup(SCOPE, PRINCIPAL))["ready"]
    services.configuration.model.return_value = (profile, {})
    assert not (await services.native.setup(SCOPE, PRINCIPAL))["credentials_configured"]
    assert "fixture-only" not in json.dumps(result)


@pytest.fixture
async def store(database):
    result = Store(database, {"hunch": DEFINITION})
    await result.open()
    try:
        yield result
    finally:
        await result.close()


async def test_prior_store_schema_is_rejected_without_a_partial_upgrade(database):
    async with await AsyncConnection.connect(database) as connection:
        await connection.execute("CREATE SCHEMA stoopwatch; CREATE TABLE stoopwatch.schema_version (singleton boolean,version int); INSERT INTO stoopwatch.schema_version VALUES(true,1)")
    old = Store(database, {"hunch": DEFINITION})
    with pytest.raises(StoopwatchError, match="schema version"):
        await old.open()
    async with await AsyncConnection.connect(database) as connection:
        [version, table] = await (await connection.execute("SELECT version,to_regclass('stoopwatch.native_requests') FROM stoopwatch.schema_version")).fetchone()
        assert version == 1 and table is None


async def test_fresh_native_ids_are_js_safe_and_initialized_once_across_replicas(database):
    stores = [Store(database, {"hunch": DEFINITION}) for _ in range(2)]
    try:
        with patch("stoopwatch.store.secrets.randbelow", return_value=17) as random_origin:
            await asyncio.gather(*(store.open() for store in stores))
        random_origin.assert_called_once_with(1 << 51)
        receipts = await asyncio.gather(*(store.submit(stage(), PRINCIPAL) for store in stores))
        origin = (1 << 51) + 17
        assert sorted(receipt.run_id for receipt in receipts) == [origin, origin + 1]
        assert all(int(float(receipt.run_id)) == receipt.run_id for receipt in receipts)
        async with stores[0].pool.connection() as connection:
            maximum = await (await connection.execute(
                "SELECT seqmax FROM pg_sequence WHERE seqrelid=pg_get_serial_sequence('stoopwatch.runs','id')::regclass")).fetchone()
            assert maximum["seqmax"] == (1 << 53) - 1
    finally:
        await asyncio.gather(*(store.close() for store in stores))
    restarted = Store(database, {"hunch": DEFINITION})
    try:
        with patch("stoopwatch.store.secrets.randbelow", side_effect=AssertionError("A restart must not reseed IDs")):
            await restarted.open()
        assert (await restarted.submit(stage(), PRINCIPAL)).run_id == origin + 2
    finally:
        await restarted.close()


async def test_fresh_store_reset_does_not_restart_at_prior_service_counters(database):
    first = Store(database, {"hunch": DEFINITION})
    try:
        with patch("stoopwatch.store.secrets.randbelow", return_value=101):
            await first.open()
        first_id = (await first.submit(stage(), PRINCIPAL)).run_id
    finally:
        await first.close()
    # A disposable fixture reset stands in for the documented fresh database.
    # Old Sentry records are independent; they are neither queried nor deleted.
    async with await AsyncConnection.connect(database) as connection:
        await connection.execute("DROP SCHEMA stoopwatch CASCADE")
    fresh = Store(database, {"hunch": DEFINITION})
    try:
        with patch("stoopwatch.store.secrets.randbelow", return_value=10001) as seed:
            await fresh.open()
        next_id = (await fresh.submit(stage(), PRINCIPAL)).run_id
        seed.assert_called_once_with(1 << 51)
        assert next_id != first_id and next_id not in range(1, 7)
        assert first_id == (1 << 51) + 101 and next_id == (1 << 51) + 10001
    finally:
        await fresh.close()


async def test_native_state_and_actions_use_persisted_sentry_uuid(store):
    accepted = await store.submit(stage(), PRINCIPAL, native=NATIVE)
    services = service()
    services.store = store
    app = create_app(None, services=services)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        state = (await post(client, "explorer/state", {"organization_id": 41, "run_id": accepted.run_id})).json()["session"]
        assert state["metadata"]["sentry_run_id"] == NATIVE["run_uuid"]
        assert {key: state["metadata"][key] for key in SCOPE.model_dump()} == SCOPE.model_dump()
        wrong = {**SCOPE.model_dump(), "run_id": accepted.run_id, "sentry_run_id": str(uuid4())}
        assert (await post(client, "explorer/brief", wrong)).status_code == 404
        cancellation = {**wrong, "payload": {"type": "stop", "request_id": str(uuid4()),
                                             "expected_revision": accepted.revision}}
        assert (await post(client, "explorer/update", cancellation)).status_code == 404
        assert (await store.read(SCOPE, accepted.run_id))["status"] == "queued"


def stage(**values):
    return StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage="investigate", **values)


async def test_native_atomic_idempotency_cross_issue_collision_and_delivery_barrier(store):
    request = stage()
    receipts = await asyncio.gather(*(store.submit(request, PRINCIPAL, native=NATIVE) for _ in range(8)))
    assert len(set(receipts)) == 1
    accepted = receipts[0]
    with pytest.raises(StoopwatchError, match="native run reference"):
        await store.submit(request.model_copy(update={"scope": SCOPE.model_copy(update={"group_id": 72})}), PRINCIPAL, native=NATIVE)
    job = await store.claim("fixture", 60)
    await store.complete(job, {"report": REPORT}, {})
    continuation = StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage="refine", run_id=accepted.run_id,
                                expected_revision=(await store.read(SCOPE, accepted.run_id))["revision"])
    with pytest.raises(StoopwatchError, match="still receiving"):
        await store.submit(continuation, PRINCIPAL, native={**NATIVE, "step": "solution"})
    deliveries = await asyncio.gather(*(store.native.claim(str(index), 60) for index in range(4)))
    [delivery] = [item for item in deliveries if item]
    assert str(delivery["run_uuid"]) == NATIVE["run_uuid"]
    assert await store.native.advance(delivery, "hook")
    assert not await store.native.advance(delivery, "done"), "The prior phase/lease cannot complete a newer delivery"
    hook = await store.native.claim("hook", 60)
    await store.native.advance(hook, "done")
    refined = await store.submit(continuation, PRINCIPAL, native={**NATIVE, "step": "solution"})
    assert refined.run_id == accepted.run_id
    assert await store.submit(continuation, PRINCIPAL, native={**NATIVE, "step": "solution"}) == refined


async def test_native_delivery_waits_for_mirror_and_persists_each_phase(store):
    accepted = await store.submit(stage(), PRINCIPAL, native=NATIVE)
    job = await store.claim("worker", 60)
    await store.fail(job, "model_truncated", "The model reply was cut off")
    bridge = SimpleNamespace(native_mirror_ready=AsyncMock(return_value=False), native_callback=AsyncMock())
    delivery = NativeDelivery(SimpleNamespace(poll_seconds=0), store, bridge, Activity(stream=io.StringIO()))
    item = await store.native.claim("a", 60)
    await delivery.deliver(item)
    bridge.native_callback.assert_not_awaited()
    bridge.native_mirror_ready.return_value = True
    await delivery.deliver(await store.native.claim("b", 60))
    args = bridge.native_callback.call_args.args
    assert args[1] == "deliver_feature_result" and args[2]["status"] == "error"
    assert args[2]["error"] == "The model reply was cut off"
    await delivery.deliver(await store.native.claim("c", 60))
    assert bridge.native_callback.call_args.args[1] == "call_on_completion_hook"
    assert await store.native.claim("d", 60) is None
    assert not (await store.read(SCOPE, accepted.run_id))["native_delivery_pending"]


async def test_delivery_retries_visible_failure_without_replaying_agent_work(store):
    accepted = await store.submit(stage(), PRINCIPAL, native=NATIVE)
    job = await store.claim("worker", 60)
    await store.complete(job, {"report": REPORT}, {})
    retry_started, allow_retry = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def callback(*_):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise StoopwatchError("sentry_unavailable", "Sentry request failed")
        if attempts == 2:
            retry_started.set()
            await allow_retry.wait()

    bridge = SimpleNamespace(native_mirror_ready=AsyncMock(return_value=True), native_callback=callback)
    output, published = io.StringIO(), asyncio.Event()
    class DeliveryActivity(Activity):
        def emit(self, event, *args, **fields):
            super().emit(event, *args, **fields)
            if event == "native_delivery_accepted":
                published.set()
    settings = SimpleNamespace(lease_seconds=60, poll_seconds=0.01, sentry=SimpleNamespace(timeout_seconds=1))
    delivery = NativeDelivery(settings, store, bridge, DeliveryActivity(stream=output))
    delivery.start()
    try:
        async with asyncio.timeout(5):
            await retry_started.wait()
            failed_delivery = await store.read(SCOPE, accepted.run_id)
            assert failed_delivery["native_delivery_error"] == "sentry_unavailable"
            assert failed_delivery["native_delivery_pending"]
            assert "native_delivery_failed" in output.getvalue()
            allow_retry.set()
            await published.wait()
        final = await store.read(SCOPE, accepted.run_id)
        assert final["status"] == "completed" and final["native_delivery_error"] is None
        assert len(final["commands"]) == 1 and attempts == 3
        assert "native_delivery_accepted" in output.getvalue()
    finally:
        await delivery.close()


async def test_native_cancel_after_project_disabled_preserves_access_owner_and_lease_fence(store):
    accepted = await store.submit(stage(), PRINCIPAL, native=NATIVE)
    job = await store.claim("worker", 60)
    run = await store.read(SCOPE, accepted.run_id)
    services = service()
    services.store = store
    services.configuration.project.side_effect = StoopwatchError("forbidden", "Project disabled")
    app = create_app(None, services=services)
    payload = {**SCOPE.model_dump(), "run_id": accepted.run_id, "sentry_run_id": NATIVE["run_uuid"],
        "payload": {"type": "stop", "request_id": str(uuid4()), "expected_revision": run["revision"]}}
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        other = PRINCIPAL.model_copy(update={"actor": Actor(type="user", id=74)})
        assert (await post(client, "explorer/update", payload, other)).status_code == 403
        services.bridge.authorize.side_effect = StoopwatchError("forbidden", "Current access revoked")
        assert (await post(client, "explorer/update", payload)).status_code == 403
        services.bridge.authorize.side_effect = None
        state = await post(client, "explorer/state", {"organization_id": 41, "run_id": accepted.run_id})
        assert state.status_code == 200
        metadata = state.json()["session"]["metadata"]["hunch"]
        assert metadata["can_cancel"] and not metadata["can_refine"] and metadata["report"] is None
        response = await post(client, "explorer/update", payload)
        assert response.status_code == 200 and response.json()["cancelled"]
        assert (await post(client, "explorer/update", payload)).json() == response.json()
        assert (await post(client, "agent/feature/run", feature())).status_code == 403
    assert not await store.heartbeat(job, 60)
    with pytest.raises(StoopwatchError, match="ownership"):
        await store.complete(job, {"report": REPORT}, {})
    assert (await store.read(SCOPE, accepted.run_id))["status"] == "cancelled"


async def test_native_http_sequence_preserves_mirror_and_deduplicates_refinements(store):
    services = service()
    services.store = store
    result = {"report": REPORT, "brief": {"filename": "hunch.md", "media_type": "text/markdown; charset=utf-8", "content": "# Fixture brief"}}
    workflow = SimpleNamespace(run=AsyncMock(return_value=(result, {})))
    worker = Worker(SimpleNamespace(lease_seconds=60), store, workflow, services.activity)
    bridge = SimpleNamespace(native_mirror_ready=AsyncMock(return_value=True), native_callback=AsyncMock())
    publisher = NativeDelivery(SimpleNamespace(poll_seconds=0), store, bridge, services.activity)

    async def finish():
        await worker.execute(await store.claim("fixture-worker", 60))
        for _ in range(2):
            await publisher.deliver(await store.native.claim("fixture-publisher", 60))

    app = create_app(None, services=services)
    async with LifespanManager(app), httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        initial = feature()
        response = await post(client, "agent/feature/run", initial)
        assert response.status_code == 200
        run_id = response.json()["run_id"]
        await finish()
        assert bridge.native_callback.call_args_list[0].args[2]["run_uuid"] == initial["ref"]
        state = (await post(client, "explorer/state", {"organization_id": 41, "run_id": run_id})).json()["session"]
        metadata = state["metadata"]["hunch"]
        assert metadata["can_refine"] and metadata["brief_available"]
        continuation = {**initial, "payload": {**initial["payload"], "step": "solution", "existing_run_id": run_id,
            "user_context": "Consider the existing tests", "hunch_request_id": str(uuid4()),
            "hunch_expected_revision": metadata["revision"]}}
        first = await post(client, "agent/feature/run", continuation)
        assert first.status_code == 200 and first.json()["run_id"] == run_id
        assert (await post(client, "agent/feature/run", continuation)).json() == first.json()
        await finish()
        # Sentry deliberately retains the same mirror UUID for every turn.
        assert bridge.native_callback.call_args_list[2].args[2]["run_uuid"] == initial["ref"]
        assert workflow.run.await_count == 2
        assert (await post(client, "agent/feature/run", continuation)).json() == first.json()
        state = (await post(client, "explorer/state", {"organization_id": 41, "run_id": run_id})).json()["session"]
        assert state["metadata"]["stopping_point"] == "solution"
        metadata = state["metadata"]["hunch"]
        assert metadata["can_refine"]
        # The same guidance is new intentional work when the UI supplies a new
        # request ID and current revision; retries keep their original identity.
        next_turn = {**continuation, "payload": {**continuation["payload"], "hunch_request_id": str(uuid4()),
            "hunch_expected_revision": metadata["revision"]}}
        assert (await post(client, "agent/feature/run", next_turn)).status_code == 200
        stale = {**next_turn, "payload": {**next_turn["payload"], "hunch_request_id": str(uuid4())}}
        assert (await post(client, "agent/feature/run", stale)).status_code == 409
