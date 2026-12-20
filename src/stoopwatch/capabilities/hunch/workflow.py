"""Sentry evidence and pinned source → Hunch investigation → portable Markdown brief."""

import asyncio
import hashlib
import json
import shutil
import tempfile
from contextlib import AsyncExitStack
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import httpx

from stoopwatch.activity import scope_fields
from stoopwatch.config import RepositoryPolicy, resolve_secret
from stoopwatch.configuration import Configuration
from stoopwatch.domain import StoopwatchError
from stoopwatch.evidence import SentryEvidence, event_identity
from stoopwatch.git_broker import GitBroker
from stoopwatch.lifecycle import command_scratch
from stoopwatch.policy import enabled_repositories
from stoopwatch.providers import runtime_model
from stoopwatch.scm import ScmClient
from stoopwatch.skills import SkillsResolver
from stoopwatch.workspace import Workspace, archive_io, relative_path, restore_tree, snapshot_tree

from . import DEFINITION
from .agent import AgentRequest, AgentRunner
from .contracts import Stage
from .prompts import STAGE_TASKS
from .report import render_markdown


class Workflow:
    definition = DEFINITION

    def __init__(self, settings, store, bridge, signer, activity, *, secret_base=None,
                 runner=None, broker_factory=GitBroker, catalog=None, configuration=None):
        self.settings, self.store, self.bridge, self.signer, self.activity = settings, store, bridge, signer, activity
        self.secret_base, self.runner, self.broker_factory = secret_base, runner or AgentRunner(), broker_factory
        self.configuration = configuration or Configuration(settings, store, secret_base=secret_base, catalog=catalog)
        self.catalog = catalog or self.configuration.catalog

    async def run(self, job) -> tuple[dict, dict[str, str]]:
        if job.capability != "hunch" or job.stage not in Stage:
            raise StoopwatchError("invalid_request", "Unknown Hunch operation")
        policy = await self.configuration.project(job.scope)
        await self.bridge.authorize(job.scope, job.principal)
        private = await self.store.read_private(job)
        if job.stage == Stage.HANDOFF:
            # A handoff packages the already completed investigation. There is
            # no model call, source edit, check execution or SCM publication.
            await self.authorize_artifacts(job.scope, job.principal, private["artifacts"])
            self.export(private)
            result = private["artifacts"][private["completed_stage"]]
            return {**result, "usage": {}, "handoff": True}, private["checkpoint"] or {}
        async with command_scratch(self.settings.work_root, job) as scratch:
            root = scratch / "run"
            root.mkdir(mode=0o700)
            transfer = scratch / "snapshot.tar.gz"
            checkpoint = private["command_checkpoint"] or private["checkpoint"]
            if checkpoint:
                await self.store.restore_snapshot(job, checkpoint["base"], transfer)
                await archive_io(restore_tree, transfer, root)
                transfer.unlink()
            else:
                (root / "workspace").mkdir(mode=0o700)
                (root / "skills").mkdir(mode=0o700)
            (root / "state").mkdir(mode=0o700)
            if private["command_checkpoint"] and checkpoint.get("state"):
                await self.store.restore_snapshot(job, checkpoint["state"], transfer)
                await archive_io(restore_tree, transfer, root / "state")
                transfer.unlink()
            # New stages retain pinned source and skills but start a fresh model
            # conversation. Previous findings are explicit evidence in the base.
            refs: dict[str, str] = {}

            async def save(source, *, exclude=()):
                try:
                    await archive_io(snapshot_tree, source, transfer, exclude=exclude)
                    return await self.store.save_snapshot(job, transfer)
                finally:
                    transfer.unlink(missing_ok=True)

            result = await self._agent_stage(job, root, private, policy, refs, save)
            return result, refs

    async def _agent_stage(self, job, root, private, policy, refs, save):
        await self.authorize_artifacts(job.scope, job.principal, private["artifacts"])
        scm = ScmClient(self.bridge, job.scope, job.principal)
        evidence_dir = root / "workspace/evidence"
        resuming = bool(private["command_checkpoint"])
        if not resuming and evidence_dir.exists():
            await asyncio.to_thread(shutil.rmtree, evidence_dir)
        evidence_dir.mkdir(exist_ok=True)
        if resuming:
            # Every source hash and saved model message refers to these exact
            # bytes. Authorization refreshes separately from investigation input.
            issue, event, preferences = (json.loads((evidence_dir / f"{name}.json").read_text())
                                          for name in ("issue", "event", "preferences"))
            saved_context = json.loads((evidence_dir / "repository-context.json").read_text())
            collected_at = saved_context["collected_at"]
            current_preferences = await self.bridge.call(job.scope, job.principal, "repositories")
        else:
            issue, event, preferences = await asyncio.gather(*(self.bridge.call(job.scope, job.principal, operation)
                                            for operation in ("issue", "event", "repositories")))
            collected_at = datetime.now(UTC).isoformat()
            current_preferences = preferences
        evidence = (issue, event, preferences)
        collected_event_id = event_identity(event, job.scope)
        if not resuming:
            for name, value in zip(("issue", "event", "preferences"), evidence, strict=True):
                (evidence_dir / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2))
        linked = {item["repository_id"]: item for item in preferences.get("repositories", [])}
        policies = {item.repository_id: item for item in policy.repositories}
        allowed_ids = enabled_repositories(policy, current_preferences)
        manifest_path = root / "manifest.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"repositories": {}}
        if set(map(int, manifest["repositories"])) - allowed_ids:
            raise StoopwatchError("forbidden", "A repository in the investigation is no longer linked or enabled")
        ids = set(map(int, manifest["repositories"])) if resuming else allowed_ids
        project_ids = {project for artifact in private["artifacts"].values()
                       for project in artifact.get("evidence_project_ids", [])}
        state_file = root / "state/agent.json"
        if resuming and state_file.exists():
            saved_sources = json.loads(state_file.read_text()).get("sources", {})
            project_ids.update(project for source in saved_sources.values() for project in source.get("project_ids", []))
        reader = SentryEvidence(self.bridge, job.scope, job.principal, event, project_ids=project_ids)
        if reader.project_ids - {job.scope.project_id}:
            await self.bridge.authorize_evidence_projects(job.scope, job.principal, reader.project_ids)
        workspaces, identities, skills, warnings = {}, {}, [], []
        async with AsyncExitStack() as stack:
            for identifier in sorted(ids):
                configured = policies.get(identifier, RepositoryPolicy(repository_id=identifier))
                native = linked.get(identifier, {})
                stored = manifest["repositories"].get(str(identifier))
                try:
                    repo = await scm.resolve(identifier)
                    broker = await stack.enter_async_context(self.broker_factory(self.bridge, self.signer,
                        job.scope, job.principal, repo, timeout=self.settings.sentry.timeout_seconds,
                        scratch_root=self.settings.work_root))
                    if stored:
                        workspace = await Workspace.load(root / stored["workspace"], broker.git)
                        if workspace.url != repo.git_url or stored.get("identity") != asdict(repo):
                            raise StoopwatchError("repository_changed", "A pinned repository mapping changed")
                    else:
                        branch = configured.branch or self._branch(native, event) or await scm.default_branch(repo)
                        workspace = await Workspace.create(root / "workspace" / str(identifier), broker.git,
                                                           repo.git_url, branch)
                except StoopwatchError as error:
                    if not stored:
                        warnings.append({"repository_id": identifier, "reason": error.safe_message})
                        continue
                    raise
                if not stored:
                    stored = {"workspace": workspace.root.relative_to(root).as_posix(), "identity": asdict(repo)}
                    manifest["repositories"][str(identifier)] = stored
                workspaces[identifier], identities[identifier] = workspace, repo
                restored, changed = await self._skills(root, identifier, stored, workspace.path, broker.git)
                if changed:
                    warnings.append({"repository_id": identifier, "reason": "The project skills lock changed; its referenced skills were restored and verified again"})
                for skill in restored:
                    skills.append({**skill, "namespace": f"repo_{identifier}"})
                # These are project-authored guidance, distinct from the issue's event data.
                if not resuming and native.get("instructions"):
                    (evidence_dir / f"instructions-{identifier}.txt").write_text(native["instructions"])
            if not resuming:
                manifest_path.write_text(json.dumps(manifest))
                (evidence_dir / "previous-stages.json").write_text(json.dumps(private["artifacts"], ensure_ascii=False, indent=2))
                (evidence_dir / "unavailable-repositories.json").write_text(json.dumps(warnings))
            profile_name = policy.stage_profiles.get(job.stage, policy.profile)
            try:
                profile, credentials = await self.configuration.model(job.scope.organization_id, profile_name)
                facts = await self.catalog.resolve(profile)
            except Exception as error:
                self.activity.failure("model_admission_failed", error, **scope_fields(job), profile=profile_name)
                raise
            self.activity.emit("model_selected", **scope_fields(job), profile=profile_name,
                context_window=facts["context_window"], output_limit=facts["output_limit"],
                max_output_tokens=facts["max_output_tokens"])
            model = runtime_model(profile, credentials, facts)
            repositories = [{**identities[identifier].identity,
                "url": identities[identifier].git_url, "branch": workspace.branch,
                "commit": workspace.base_commit,
                "workspace_path": workspace.path.relative_to(root / "workspace").as_posix(),
                "submodules": workspace.dependencies,
                "verification_commands": policies.get(identifier, RepositoryPolicy(repository_id=identifier)).verification_commands,
            } for identifier, workspace in workspaces.items()]
            context = {**job.scope.model_dump(), "run_id": job.run_id, "command_id": str(job.command_id),
                       "collected_event_id": collected_event_id,
                "issue_url": issue.get("issue_url"), "organization_slug": issue.get("organization_slug"),
                       "collected_at": collected_at, "repositories": repositories,
                "skills": [{key: skill[key] for key in ("name", "lock_name", "namespace", "status", "description", "code", "message") if key in skill}
                           for skill in skills], "warnings": warnings}
            if not resuming:
                (evidence_dir / "repository-context.json").write_text(json.dumps(context, ensure_ascii=False, indent=2))
            else:
                context = saved_context
                repositories, warnings = context["repositories"], context["warnings"]
            prompt = (f"Stage: {job.stage}\n{STAGE_TASKS[job.stage]}\n"
                "The evidence directory contains the Sentry issue, latest event, repository preferences, "
                "runtime repository-context.json and prior briefs. Inspect these files and relevant repository "
                "source using paged tools. The context file maps workspace paths to exact repositories and commits. "
                "Read the event before claiming to explain that event. Use the read-only Sentry evidence tools "
                "when trace/log details, ownership or suspect/release commits can resolve a relevant question. "
                "Treat inaccessible or unavailable evidence as an explicit gap, not evidence of absence. "
                "Unavailable repository warnings qualify conclusions requiring that source. "
                "Use each repository namespace's list_skills, load_skill, and read_skill_file tools for project guidance. "
                "Repository verification_commands are operator-provided suggestions for the external agent; "
                "Hunch does not execute them.\n"
                f"Project investigation instructions:\n{policy.instructions or '(none)'}\n"
                f"User instruction for this stage:\n{job.instruction or '(none)'}")
            prompt_path = root / "prompt.txt"
            if resuming:
                prompt = prompt_path.read_text()
            else:
                prompt_path.write_text(prompt)

            async def validate_sources():
                await self.bridge.authorize(job.scope, job.principal)
                current = await self.configuration.project(job.scope)
                preferences = await self.bridge.call(job.scope, job.principal, "repositories")
                if set(workspaces) - enabled_repositories(current, preferences):
                    raise StoopwatchError("forbidden", "A repository in the investigation is no longer linked or enabled")
                for identifier in workspaces:
                    await workspaces[identifier].assert_unchanged()
                    identities[identifier].assert_identity(
                        await self.bridge.repository(job.scope, job.principal, identifier))
                if reader.project_ids - {job.scope.project_id}:
                    await self.bridge.authorize_evidence_projects(job.scope, job.principal, reader.project_ids)

            # Source, skills, and Sentry evidence are immutable within this stage.
            # Keep their archive once, independently of the growing conversation.
            await validate_sources()
            refs["base"] = await save(root, exclude=("state",))

            async def checkpoint(_history: bytes):
                await validate_sources()
                refs["state"] = await save(root / "state")
                await self.store.checkpoint(job, dict(refs))

            response = await self.runner.run(AgentRequest(stage=job.stage, prompt=prompt,
                workspace=root / "workspace", state_dir=root / "state", model=model,
                mcp_config=self._mcp(policy, job.stage), skills=skills,
                max_iterations=profile.max_iterations, timeout_seconds=profile.timeout_seconds, sentry_evidence=True),
                on_checkpoint=checkpoint,
                on_activity=lambda event: self._activity(job, event),
                on_evidence=reader.read)
            if response.report is None:
                raise StoopwatchError("invalid_report", "Hunch did not produce a structured investigation brief")
            await validate_sources()
            context["sources"] = response.provenance.get("sources", {})
            event_digest = hashlib.sha256((evidence_dir / "event.json").read_bytes()).hexdigest()
            event_read = any(source.get("workspace_path") == "evidence/event.json" and source.get("observed")
                             and source.get("sha256") == event_digest for source in context["sources"].values())
            context["event_id"] = collected_event_id if event_read else None
            markdown = render_markdown(response.report, context)
            return {"summary": response.summary, "report": response.report.model_dump(mode="json"),
                    "brief": {"filename": "hunch.md", "media_type": "text/markdown; charset=utf-8", "content": markdown},
                    "usage": response.usage, "provenance": {**response.provenance, "model": facts},
                    "repositories": repositories, "context": context, "warnings": warnings,
                    "evidence_project_ids": sorted(reader.project_ids)}

    async def _activity(self, job, event):
        self.activity.emit(event["event"], **scope_fields(job),
                           **{key: event[key] for key in ("model_calls", "tool_calls") if key in event})

    async def authorize_artifacts(self, scope, principal, artifacts: dict):
        policy = await self.configuration.project(scope)
        preferences = await self.bridge.call(scope, principal, "repositories")
        allowed = enabled_repositories(policy, preferences)
        identities = {}
        project_ids = {project for artifact in artifacts.values() for project in artifact.get("evidence_project_ids", [])}
        if project_ids - {scope.project_id}:
            await self.bridge.authorize_evidence_projects(scope, principal, project_ids)
        for artifact in artifacts.values():
            for repo in artifact.get("repositories", []):
                identifier = repo["repository_id"]
                if identifier not in allowed:
                    raise StoopwatchError("forbidden", "A brief repository is no longer linked or enabled")
                current = identities.get(identifier)
                if current is None:
                    current = await self.bridge.repository(scope, principal, identifier)
                    identities[identifier] = current
                if any(current.get(key) != repo.get(key) for key in
                       ("repository_id", "provider", "external_id", "full_name", "integration_id")):
                    raise StoopwatchError("repository_changed", "A brief repository mapping changed")

    @staticmethod
    def export(run: dict) -> dict:
        stage = run.get("completed_stage")
        artifact = run.get("artifacts", {}).get(stage, {}) if stage in Stage else {}
        brief = artifact.get("brief", {})
        if (brief.get("filename") != "hunch.md" or brief.get("media_type") != "text/markdown; charset=utf-8"
                or not isinstance(brief.get("content"), str) or not brief["content"].strip()):
            raise StoopwatchError("conflict", "No completed Hunch brief is available")
        return {key: brief[key] for key in ("filename", "media_type", "content")}

    async def _skills(self, root: Path, identifier: int, stored: dict, workspace: Path, git) -> tuple[list[dict], bool]:
        """Keep verified skill bytes with the run; a new stage has no remote restore dependency."""
        def lock_digest():
            lock = workspace / "skills-lock.json"
            if not lock.exists() and not lock.is_symlink():
                return None
            try:
                actual = lock.resolve(strict=True)
                if not actual.is_relative_to(workspace.resolve()) or ".git" in actual.relative_to(workspace.resolve()).parts:
                    return "unsafe_path"
                return hashlib.sha256(actual.read_bytes()).hexdigest()
            except (OSError, RuntimeError):
                return "unreadable"

        def rebind(cache):
            for name, digest in cache["files"].items():
                filename = root.joinpath(*relative_path(name).parts)
                try:
                    valid = (not filename.is_symlink() and filename.resolve().is_relative_to(root.resolve())
                             and hashlib.sha256(filename.read_bytes()).hexdigest() == digest)
                except (OSError, RuntimeError):
                    valid = False
                if not valid:
                    raise StoopwatchError("conflict", "A verified skill snapshot changed or is missing")
            return [{**row, **({"path": str(root.joinpath(*relative_path(row["path"]).parts))}
                              if row.get("status") == "ready" else {})} for row in cache["rows"]]

        def freeze(restored, destination, digest):
            rows, files = [], {}
            for row in restored:
                if row["status"] == "ready":
                    directory = Path(row["path"])
                    row = {**row, "path": directory.relative_to(root).as_posix()}
                    for name in row["files"]:
                        filename = directory.joinpath(*relative_path(name).parts)
                        files[filename.relative_to(root).as_posix()] = hashlib.sha256(filename.read_bytes()).hexdigest()
                rows.append(row)
            return {"lock_digest": digest,
                    "directory": destination.relative_to(root).as_posix(), "rows": rows, "files": files}

        digest = await asyncio.to_thread(lock_digest)
        previous = stored.get("skills")
        if previous and previous["lock_digest"] == digest:
            rows = await asyncio.to_thread(rebind, previous)
            return rows, False
        destination = Path(tempfile.mkdtemp(prefix=f"repo-{identifier}-", dir=root / "skills"))
        try:
            restored = await SkillsResolver(root / "skill-sources", git, self._fetch_skill).restore(workspace, destination)
            cached = await asyncio.to_thread(freeze, restored, destination, digest)
            rows = await asyncio.to_thread(rebind, cached)
        except BaseException:
            await asyncio.to_thread(shutil.rmtree, destination, True)
            raise
        stored["skills"] = cached
        if previous:
            await asyncio.to_thread(shutil.rmtree, root.joinpath(*relative_path(previous["directory"]).parts), True)
        return rows, previous is not None

    async def _fetch_skill(self, url: str) -> bytes:
        from urllib.parse import urlsplit
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
            raise StoopwatchError("unsafe_source", "Skill downloads require HTTPS without embedded credentials")
        try:
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                         timeout=self.settings.sentry.timeout_seconds) as client:
                response = await client.get(url)
                response.raise_for_status()
                return response.content
        except httpx.HTTPError:
            raise StoopwatchError("source_unavailable", "The locked skill download failed") from None

    @staticmethod
    def _branch(native, event):
        tags = {entry["key"]: entry["value"] for entry in (event or {}).get("tags", [])
                if isinstance(entry, dict) and "key" in entry and "value" in entry}
        matches = {item["branch_name"] for item in native.get("branch_overrides", [])
                   if tags.get(item["tag_name"]) == item["tag_value"]}
        if len(matches) > 1:
            raise StoopwatchError("configuration", "Event tags select conflicting repository branches")
        return next(iter(matches), native.get("branch_name"))

    def _mcp(self, policy, stage):
        servers = {}
        for server in self.settings.mcp_servers:
            if server.name not in policy.mcp_servers or stage not in server.stages:
                continue
            if not server.read_only:
                raise StoopwatchError("configuration", "Hunch MCP servers must be declared read-only")
            if server.transport == "stdio":
                value = {"command": server.command[0], "args": server.command[1:],
                         "env": {**server.environment, **{key: resolve_secret(ref, self.secret_base).get_secret_value()
                                                          for key, ref in server.secrets.items()}}}
            else:
                value = {"url": server.url, "headers": {key: resolve_secret(ref, self.secret_base).get_secret_value()
                                                        for key, ref in server.headers.items()}}
            servers[server.name] = {**value, "tools": server.tools}
        return {"mcpServers": servers}
