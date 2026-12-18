"""Effective Hunch settings and write-only, encrypted organization credentials.

Every lookup reads PostgreSQL. Deployment configuration is a fallback, never a
process-local cache of UI changes. Queued stages select current settings when
starting; running stages keep that selection and recheck access at checkpoints.
"""

import json
import os
from typing import Annotated

from cryptography.fernet import Fernet, InvalidToken
from pydantic import Field, SecretStr, StrictInt, model_validator

from .config import EnvironmentSecret, ModelOptions, ProjectConfiguration, ProjectPolicy, resolve_secret
from .domain import StoopwatchError, StrictModel

ProfileName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")]

# These are credential fields, not a restriction on supported SDK behavior flags
# or ordinary custom headers. Deployment configuration predates this UI, so
# redact such values when showing a read-only deployment profile as well.
CREDENTIAL_FIELDS = {"api_key", "apikey", "authorization", "proxy_authorization", "x_api_key", "access_token"}


def public_options(value):
    if isinstance(value, dict):
        return {key: "[redacted]" if key.lower().replace("-", "_") in CREDENTIAL_FIELDS else public_options(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [public_options(item) for item in value]
    return value


class OrganizationRequest(StrictModel):
    organization_id: StrictInt = Field(gt=0)


class ProjectRead(OrganizationRequest):
    project_id: StrictInt = Field(gt=0)


class ProjectSave(ProjectRead):
    expected_revision: StrictInt = Field(ge=0)
    settings: ProjectConfiguration


class ProfileDelete(OrganizationRequest):
    name: ProfileName
    expected_revision: StrictInt = Field(ge=0)


class ProfileSave(ProfileDelete):
    profile: ModelOptions
    api_key: SecretStr | None = None

    @model_validator(mode="after")
    def credentials_are_write_only(self):
        profile = self.profile.model_dump(mode="json")
        if public_options(profile) != profile:
            raise ValueError("Put endpoint credentials in the write-only API key field")
        return self


REQUESTS = {"project_read": ProjectRead, "project_save": ProjectSave,
            "profiles_read": OrganizationRequest, "profile_save": ProfileSave, "profile_delete": ProfileDelete}


class SettingsCipher:
    def __init__(self, settings, secret_base=None):
        reference = settings.settings_encryption_key
        if reference is None and "STOOPWATCH_SETTINGS_ENCRYPTION_KEY" in os.environ:
            reference = EnvironmentSecret(kind="env", name="STOOPWATCH_SETTINGS_ENCRYPTION_KEY")
        self.fernet = None
        if reference is not None:
            try:
                self.fernet = Fernet(resolve_secret(reference, secret_base).get_secret_value())
            except (ValueError, StoopwatchError):
                raise StoopwatchError("configuration", "The settings encryption key is unavailable or invalid") from None

    def require(self):
        if self.fernet is None:
            raise StoopwatchError("settings_encryption_unavailable",
                                  "Configure STOOPWATCH_SETTINGS_ENCRYPTION_KEY to manage model credentials")
        return self.fernet

    def encrypt(self, organization_id, name, key: SecretStr) -> str:
        payload = {"organization_id": organization_id, "name": name, "api_key": key.get_secret_value()}
        return self.require().encrypt(json.dumps(payload, separators=(",", ":")).encode()).decode()

    def decrypt(self, organization_id, name, ciphertext) -> SecretStr:
        fernet = self.require()
        try:
            payload = json.loads(fernet.decrypt(ciphertext))
            if (payload["organization_id"] != organization_id or payload["name"] != name
                    or not isinstance(payload["api_key"], str) or not payload["api_key"]):
                raise ValueError("Mismatched credential identity")
            return SecretStr(payload["api_key"])
        except (InvalidToken, ValueError, TypeError, KeyError):
            raise StoopwatchError("configuration", "The saved model credential could not be decrypted") from None


class Configuration:
    def __init__(self, settings, store, *, secret_base=None, cipher=None):
        self.settings, self.store, self.secret_base = settings, store, secret_base
        self.cipher = cipher or SettingsCipher(settings, secret_base)

    def _deployment_project(self, organization_id, project_id):
        return next((project for project in self.settings.projects
                     if (project.organization_id, project.project_id) == (organization_id, project_id)), None)

    def _project(self, organization_id, project_id, row):
        if row:
            return ProjectConfiguration.model_validate(row["settings"]), row["revision"], "database"
        deployment = self._deployment_project(organization_id, project_id)
        if deployment:
            return ProjectConfiguration.model_validate(deployment.model_dump(
                exclude={"organization_id", "project_id"})), 0, "deployment"
        return ProjectConfiguration(enabled=False), 0, "unconfigured"

    async def project(self, scope) -> ProjectPolicy:
        async with self.store.configuration.session(scope.organization_id) as session:
            configured, _, _ = self._project(scope.organization_id, scope.project_id,
                                             await session.project(scope.project_id))
        if not configured.enabled:
            raise StoopwatchError("forbidden", "This Sentry project is not enabled in Stoopwatch")
        return ProjectPolicy(organization_id=scope.organization_id, project_id=scope.project_id,
                             **configured.model_dump())

    async def model(self, organization_id, name) -> tuple[ModelOptions, SecretStr]:
        deployment = self.settings.profiles.get(name)
        if deployment:
            return ModelOptions.model_validate(deployment.model_dump(exclude={"api_key"})), resolve_secret(
                deployment.api_key, self.secret_base)
        async with self.store.configuration.session(organization_id) as session:
            row = await session.profile(name)
        if not row:
            raise StoopwatchError("configuration", "The selected model profile is no longer available")
        return ModelOptions.model_validate(row["profile"]), self.cipher.decrypt(
            organization_id, name, row["encrypted_api_key"])

    @staticmethod
    def _public_profile(row):
        return {"name": row["name"], "source": "database", "revision": row["revision"],
                "profile": public_options(ModelOptions.model_validate(row["profile"]).model_dump(mode="json")),
                "api_key_configured": bool(row["encrypted_api_key"])}

    async def _profiles(self, session):
        profiles = {name: {"name": name, "source": "deployment", "revision": 0,
                          "profile": public_options(profile.model_dump(mode="json", exclude={"api_key"})),
                          "api_key_configured": True} for name, profile in self.settings.profiles.items()}
        for row in await session.profiles():
            if row["name"] not in profiles:
                profiles[row["name"]] = self._public_profile(row)
        return [profiles[name] for name in sorted(profiles)]

    async def _project_response(self, session, project_id):
        settings, revision, source = self._project(session.organization_id, project_id,
                                                   await session.project(project_id))
        return {"revision": revision, "source": source, "settings": settings.model_dump(mode="json"),
                "profiles": await self._profiles(session), "mcp_servers": [
                    server.model_dump(mode="json", include={"name", "read_only", "stages", "tools"})
                    for server in self.settings.mcp_servers], "encryption_available": self.cipher.fernet is not None}

    async def handle(self, action, payload, principal, bridge):
        project_id = getattr(payload, "project_id", None)
        write = action in {"project_save", "profile_save", "profile_delete"}
        await bridge.authorize_settings(principal, payload.organization_id, project_id=project_id, write=write)
        async with self.store.configuration.session(payload.organization_id, write=write) as session:
            if action == "project_read":
                return await self._project_response(session, payload.project_id)
            if action == "profiles_read":
                return {"profiles": await self._profiles(session), "encryption_available": self.cipher.fernet is not None}
            if action == "project_save":
                session.expect_revision(await session.project(payload.project_id), payload.expected_revision)
                names = {profile["name"] for profile in await self._profiles(session)}
                selected = {payload.settings.profile, *payload.settings.stage_profiles.values()} - {None}
                if not selected <= names:
                    raise StoopwatchError("invalid_request", "The project selects an unavailable model profile")
                if not set(payload.settings.mcp_servers) <= {server.name for server in self.settings.mcp_servers}:
                    raise StoopwatchError("invalid_request", "The project selects an unavailable MCP server")
                await session.save_project(payload.project_id, payload.settings.model_dump(mode="json"),
                                           payload.expected_revision + 1, principal.actor.user_id)
                return await self._project_response(session, payload.project_id)
            if payload.name in self.settings.profiles:
                raise StoopwatchError("forbidden", "Deployment model profiles are read-only")
            row = await session.profile(payload.name)
            session.expect_revision(row, payload.expected_revision)
            if action == "profile_save":
                supplied = payload.api_key.get_secret_value().strip() if payload.api_key is not None else ""
                if supplied:
                    encrypted = self.cipher.encrypt(payload.organization_id, payload.name, SecretStr(supplied))
                elif row:
                    encrypted = row["encrypted_api_key"]
                else:
                    raise StoopwatchError("invalid_request", "A new model profile requires an API key")
                await session.save_profile(payload.name, payload.profile.model_dump(mode="json"), encrypted,
                                           principal.actor.user_id)
                return {"profile": self._public_profile(await session.profile(payload.name))}
            if action == "profile_delete":
                if row is None:
                    raise StoopwatchError("not_found", "The model profile was not found")
                projects = {project.project_id: project for project in self.settings.projects
                            if project.organization_id == payload.organization_id}
                for project in await session.projects():
                    projects[project["project_id"]] = ProjectConfiguration.model_validate(project["settings"])
                if any(payload.name in {project.profile, *project.stage_profiles.values()}
                       for project in projects.values()):
                    raise StoopwatchError("conflict", "A project still references this model profile")
                await session.delete_profile(payload.name)
                return {"deleted": payload.name}
            raise StoopwatchError("not_found", "Unknown settings operation")
