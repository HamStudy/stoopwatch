"""Full stage sequence with real PostgreSQL/Git/SDK and local transport fixtures."""

import asyncio
import io
import json
import os
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

import pytest
from psycopg import AsyncConnection, sql
from test_agent import call, finish, response
from workspace_fixtures import commit, git, repository

from stoopwatch.activity import Activity
from stoopwatch.capabilities.hunch import DEFINITION
from stoopwatch.capabilities.hunch.contracts import Stage
from stoopwatch.capabilities.hunch.workflow import Workflow
from stoopwatch.config import Settings
from stoopwatch.domain import Actor, Principal, Scope, StageRequest, StoopwatchError
from stoopwatch.skills import content_hash
from stoopwatch.store import Store

SCOPE = Scope(organization_id=41, project_id=59, group_id=71)
PRINCIPAL = Principal(actor=Actor(type="user", id=73), organization_id=41, project_id=59)
GUIDANCE = b"---\nname: investigation\ndescription: Fixture investigation guidance\n---\nDistinguish observed evidence from assumptions.\n"


class PrivateDSN(str):
    def __repr__(self):
        return "'<disposable local PostgreSQL test database>'"


@pytest.fixture
async def database():
    configured = os.getenv("STOOPWATCH_TEST_DATABASE_URL")
    if not configured:
        pytest.skip("Set STOOPWATCH_TEST_DATABASE_URL to a disposable *_test PostgreSQL database")
    base = urlsplit(configured)
    assert unquote(base.path).endswith("_test")
    name = "stoopwatch_workflow_" + uuid4().hex + "_test"
    admin = await AsyncConnection.connect(configured, autocommit=True)
    await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield PrivateDSN(urlunsplit((base.scheme, base.netloc, "/" + name, base.query, base.fragment)))
    finally:
        await admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))
        await admin.close()


class Bridge:
    timeout_seconds = 30

    def __init__(self, remote):
        self.remote, self.authorizations = remote, 0
        self.identity_change = False
        self.skill_remote, self.skill_clones = None, 0

    async def authorize(self, scope, principal):
        principal.assert_scope(scope)
        self.authorizations += 1

    async def repository(self, scope, principal, identifier):
        await self.authorize(scope, principal)
        assert identifier == 1
        return {"repository_id": 1, "provider": "gitlab", "external_id": "fixture.invalid:1",
                "full_name": "team/project", "integration_id": 2 if self.identity_change else 1}

    async def call(self, scope, principal, operation):
        await self.authorize(scope, principal)
        return {"issue": {"title": "Fixture failure", "issue_url": "https://sentry.fixture.invalid/organizations/team/issues/71/", "organization_slug": "team"}, "event": {"tags": []},
                "repositories": {"repositories": [{"repository_id": 1, "branch_name": "main"}]}}[operation]

    async def scm(self, scope, principal, identifier, request=None):
        await self.repository(scope, principal, identifier)
        if request is None:
            return {"data": {"attributes": {"provider_name": "gitlab", "path": "team/project",
                "external_id": "fixture.invalid:1", "web_base_url": "https://fixture.invalid",
                "organization_id": scope.organization_id, "is_active": True, "integration_id": 1}}}
        path = request["path"]
        if path == "/projects/1":
            return {"default_branch": "main"}
        raise AssertionError("Hunch attempted an unsupported SCM operation")


class Broker:
    """Only transport is replaced; recursive repository and skill clones remain real Git."""

    def __init__(self, bridge, _signer, _scope, _principal, _repository, **kwargs):
        self.bridge, self.options = bridge, kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def git(self, argv, cwd=None):
        assert "push" not in argv and "commit" not in argv
        rewrite = f"url.{self.bridge.remote.as_uri()}.insteadOf=https://fixture.invalid/team/project.git"
        options = ["-c", rewrite]
        if self.bridge.skill_remote is not None:
            options.extend(["-c", f"url.{self.bridge.skill_remote.as_uri()}.insteadOf=https://fixture.invalid/team/skills.git"])
            if "clone" in argv and "https://fixture.invalid/team/skills.git" in argv:
                self.bridge.skill_clones += 1
        return await git([*options, *argv], cwd)


class Model:
    def __init__(self):
        self.requests, self.errors, self.skill_stages = [], [], []
        self.fixed_reply = None

    def reply(self, body):
        self.requests.append(body)
        if self.fixed_reply is not None:
            return finish(summary=self.fixed_reply)
        prompt = next(item["content"] for item in body["messages"] if item["role"] == "user")
        stage = prompt.splitlines()[0].removeprefix("Stage: ")
        turns = [item for item in body["messages"] if item["role"] == "assistant"]
        if not turns:
            calls = [call("list_source", {}, "files"), call("list_skills", {}, "skills")]
            return response(text=None, calls=calls)
        results = {}
        for item in body["messages"]:
            if item["role"] == "tool":
                try:
                    value = json.loads(item["content"])
                except ValueError:
                    value = item["content"]
                results[item["tool_call_id"]] = value
        path = next(item["path"] for item in results["files"]["entries"] if item["path"].endswith("/large.py"))
        if len(turns) == 1:
            [skill] = results["skills"]
            assert skill["status"] == "ready", f"Skill not restored for {stage}: {skill}"
            return response(text=None, calls=[call("read_source", {"path": path, "offset": 39980}, "source"),
                                               call("read_skill", {"name": skill["name"]}, "guidance")])
        assert "Distinguish observed evidence from assumptions." in results["guidance"]["content"]
        if stage not in self.skill_stages:
            self.skill_stages.append(stage)
        assert "VALUE = 1" in results["source"]["content"]
        return finish(summary=f"{stage} complete with verified skill guidance.", source=path)


@pytest.fixture
def model_endpoint():
    model = Model()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, value = 200, model.reply(body)
            except Exception as error:
                model.errors.append(str(error))
                status, value = 500, {"error": {"message": "Fixture model assertion failed"}}
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", model
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def settings(tmp_path, model_endpoint, monkeypatch):
    url, _ = model_endpoint
    secret = {"kind": "env", "name": "STOOPWATCH_WORKFLOW_FIXTURE_KEY"}
    monkeypatch.setenv(secret["name"], "fixture-provider-key")
    return Settings.model_validate({"database": secret, "work_root": str(tmp_path / "scratch"),
        "sentry": {"base_url": "https://sentry.fixture.invalid", "signing_secrets": [secret],
                   "scm_rpc_secret": secret, "git_private_key": secret},
        "profiles": {"fixture": {"provider": "openai", "model": "fixture-tool-model", "base_url": url,
            "api_key": secret, "context_window": 128000, "output_limit": 16384}},
        "projects": [{"organization_id": 41, "project_id": 59, "profile": "fixture",
            "repositories": [{"repository_id": 1, "verification_commands": ["python -m pytest"]}]}]})


@pytest.fixture
async def project_bridge(tmp_path):
    skill_source = await repository(tmp_path / "skill-origin", {"investigation/SKILL.md": GUIDANCE})
    lock = {"version": 2, "skills": {"investigation": {"source": "https://fixture.invalid/team/skills.git",
        "sourceType": "gitlab", "skillPath": "investigation/SKILL.md",
        "computedHash": content_hash({"SKILL.md": GUIDANCE}, 2)}}}
    source = await repository(tmp_path / "origin", {"large.py": ("# context\n" * 4000 + "VALUE = 1\n").encode(),
        "guidance/investigation/SKILL.md": GUIDANCE, "skills-lock.json": json.dumps(lock).encode()})
    remote = tmp_path / "remote.git"
    await git(["clone", "--bare", str(source), str(remote)])
    bridge = Bridge(remote)
    bridge.skill_remote = skill_source
    return bridge


async def test_investigate_and_repeated_refine_keep_source_and_verified_skills_pinned_across_restarts(
    database, model_endpoint, settings, project_bridge,
):
    _, model = model_endpoint
    bridge, skill_source, remote = project_bridge, project_bridge.skill_remote, project_bridge.remote
    initial_head = (await git(["rev-parse", "HEAD"], remote)).strip()
    logs = io.StringIO()
    run_id = None
    for index, stage in enumerate((Stage.INVESTIGATE, Stage.REFINE, Stage.REFINE)):
        store = Store(database, {"hunch": DEFINITION})
        await store.open()
        saved_archives = []
        save_snapshot = store.save_snapshot

        async def record_snapshot(job, archive, _saved=saved_archives, _save=save_snapshot):
            with tarfile.open(archive, "r:gz") as packed:
                _saved.append([member.name for member in packed])
            return await _save(job, archive)

        store.save_snapshot = record_snapshot
        try:
            revision = (await store.read(SCOPE, run_id))["revision"] if run_id else None
            accepted = await store.submit(StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage=stage,
                run_id=run_id, expected_revision=revision), PRINCIPAL)
            run_id = accepted.run_id
            job = await store.claim("fixture-worker-" + uuid4().hex, 60)
            workflow = Workflow(settings, store, bridge, None, Activity(stream=logs), broker_factory=Broker)
            try:
                result, checkpoint = await workflow.run(job)
            except Exception:
                assert not model.errors, model.errors
                raise
            assert not model.errors
            assert set(checkpoint) == {"base", "state"}
            assert all(isinstance(value, str) for value in checkpoint.values())
            bases = [names for names in saved_archives if any(name.startswith("workspace/") for name in names)]
            states = [names for names in saved_archives if "agent.json" in names]
            assert len(bases) == 1, "Archive source once per stage, not once per model step"
            assert len(states) > 1 and len(bases) + len(states) == len(saved_archives)
            assert not any(name == "state" or name.startswith("state/") for name in bases[0])
            assert all(not any(name.startswith("workspace/") for name in names) for names in states)
            await store.complete(job, result, checkpoint)
            state = await store.read(SCOPE, run_id)
            assert state["status"] == "completed"
            assert not list(settings.work_root.iterdir()), "Run scratch must be removed after each stage"
            await workflow.authorize_artifacts(SCOPE, PRINCIPAL, state["artifacts"])
            brief = workflow.export(state)
            assert brief["content"] == result["brief"]["content"]
            assert f"{stage} complete" in brief["content"]
            assert initial_head in brief["content"]
            assert "python -m pytest" in brief["content"]
            assert "https://sentry.fixture.invalid/organizations/team/issues/71/" in brief["content"]
            assert "Proposed fix" in brief["content"] and "not recorded test results" in brief["content"]
            [repo] = result["repositories"]
            assert repo["commit"] == initial_head and repo["integration_id"] == 1
            assert "checks" not in repo and "diff" not in repo
            if index == 0:
                (skill_source / "investigation/SKILL.md").write_text("upstream changed after verification")
                await commit(skill_source)
        finally:
            await store.close()
    assert model.skill_stages == ["investigate", "refine"]
    assert bridge.skill_clones == 1
    assert (await git(["rev-parse", "HEAD"], remote)).strip() == initial_head
    assert (await git(["show", "HEAD:large.py"], remote)).endswith("VALUE = 1\n")
    assert "fixture-provider-key" not in logs.getvalue()
    assert "model_selected" in logs.getvalue()


async def test_investigation_continues_with_explicit_warning_when_clone_is_unavailable(
    tmp_path, database, model_endpoint, settings,
):
    _, model = model_endpoint
    model.fixed_reply = "Evidence-only investigation; repository source was unavailable."
    bridge = Bridge(tmp_path / "absent.git")

    class UnavailableBroker(Broker):
        async def git(self, argv, cwd=None):
            if "clone" in argv:
                raise StoopwatchError("source_unavailable", "Fixture repository clone is unavailable")
            return await super().git(argv, cwd)

    store = Store(database, {"hunch": DEFINITION})
    await store.open()
    try:
        await store.submit(StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage=Stage.INVESTIGATE), PRINCIPAL)
        job = await store.claim("fixture-worker", 60)
        workflow = Workflow(settings, store, bridge, None, Activity(stream=io.StringIO()), broker_factory=UnavailableBroker)
        result, checkpoint = await workflow.run(job)
        await store.complete(job, result, checkpoint)
        assert result["summary"] == model.fixed_reply
        assert result["report"]["status"] == "needs_context"
        assert result["warnings"] == [{"repository_id": 1, "reason": "Fixture repository clone is unavailable"}]
        assert "Fixture repository clone is unavailable" in result["brief"]["content"]
        assert result["repositories"] == []
    finally:
        await store.close()


@pytest.mark.parametrize("change,kind", [("repository", "forbidden"), ("identity", "repository_changed")])
async def test_brief_export_revalidates_current_repository_access_and_identity(
    database, settings, project_bridge, change, kind,
):
    store = Store(database, {"hunch": DEFINITION})
    await store.open()
    try:
        accepted = await store.submit(StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage=Stage.INVESTIGATE), PRINCIPAL)
        job = await store.claim("fixture-worker", 60)
        activity = Activity(stream=io.StringIO())
        result, checkpoint = await Workflow(settings, store, project_bridge, None, activity,
                                             broker_factory=Broker).run(job)
        await store.complete(job, result, checkpoint)
        if change == "repository":
            project = settings.projects[0].model_copy(update={"repositories": [], "use_linked_repositories": False})
            settings = settings.model_copy(update={"projects": [project]})
        else:
            project_bridge.identity_change = True
        workflow = Workflow(settings, store, project_bridge, None, activity, broker_factory=Broker)
        state = await store.read(SCOPE, accepted.run_id)
        with pytest.raises(StoopwatchError) as failure:
            await workflow.authorize_artifacts(SCOPE, PRINCIPAL, state["artifacts"])
        assert failure.value.kind == kind
    finally:
        await store.close()


def test_export_requires_a_completed_brief_and_keeps_last_completed_stage():
    brief = {"filename": "hunch.md", "media_type": "text/markdown; charset=utf-8", "content": "# Previous complete brief"}
    run = {"stage": "refine", "status": "running", "completed_stage": "investigate", "artifacts": {"investigate": {"brief": brief}}}
    assert Workflow.export(run) == brief
    with pytest.raises(StoopwatchError) as failure:
        Workflow.export({"completed_stage": None, "artifacts": {}})
    assert failure.value.kind == "conflict"


async def test_mutated_source_cannot_be_exported_as_the_original_commit(database, settings, project_bridge):
    from test_agent import report

    from stoopwatch.capabilities.hunch.agent import AgentResult
    from stoopwatch.capabilities.hunch.report import InvestigationReport

    class MutatingRunner:
        async def run(self, request, **_kwargs):
            source = await asyncio.to_thread(lambda: next(request.workspace.rglob("large.py")))
            source.write_text("VALUE = 999\n")
            return AgentResult("Unsupported mutation", {}, {}, InvestigationReport.model_validate(report()))

    store = Store(database, {"hunch": DEFINITION})
    await store.open()
    try:
        await store.submit(StageRequest(request_id=uuid4(), scope=SCOPE, capability="hunch", stage=Stage.INVESTIGATE), PRINCIPAL)
        job = await store.claim("fixture-worker", 60)
        with pytest.raises(StoopwatchError) as failure:
            await Workflow(settings, store, project_bridge, None, Activity(stream=io.StringIO()),
                           runner=MutatingRunner(), broker_factory=Broker).run(job)
        assert failure.value.kind == "source_changed"
        assert not list(settings.work_root.iterdir())
    finally:
        await store.close()
