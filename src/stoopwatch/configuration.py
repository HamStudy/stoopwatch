"""Effective settings, provider setup and encrypted organization credentials.

Database settings are read on demand across pods. Model setup uses the same
provider registry, catalog and probe runner as investigation and the CLI.
"""

import json
import os
import time
from typing import Annotated, Literal

from cryptography.fernet import Fernet, InvalidToken
from pydantic import Field, SecretStr, StrictInt, field_validator, model_validator

from .config import EnvironmentSecret, ModelOptions, ProjectConfiguration, ProjectPolicy, resolve_secret
from .domain import StoopwatchError, StrictModel
from .models import ModelCatalog
from .probing import PROBE_MAX_ITERATIONS, PROBE_TIMEOUT_SECONDS
from .providers import get_provider, provider_catalog, resolve_profile_credentials, validate_profile

ProfileName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]*$")]
PROBE_DEFAULTS = {"timeout_seconds": PROBE_TIMEOUT_SECONDS, "max_iterations": PROBE_MAX_ITERATIONS}
CREDENTIAL_FIELDS = {"api_key", "apikey", "authorization", "proxy_authorization", "x_api_key", "access_token",
                     "aws_secret_access_key", "aws_session_token", "service_account_json", "client_secret"}


def public_options(value):
    """Defense in depth for legacy deployment options, which predate UI validation."""
    sensitive = CREDENTIAL_FIELDS | {field["name"] for provider in provider_catalog()
        for mode in provider["auth_modes"] for field in mode["fields"]}

    def redact(item):
        if isinstance(item, dict):
            return {key: "[redacted]" if key.lower().replace("-", "_") in sensitive else redact(value)
                    for key, value in item.items()}
        if isinstance(item, list):
            return [redact(value) for value in item]
        return item
    return redact(value)


def invalid_fields(message, **fields):
    error = StoopwatchError("invalid_request", message)
    error.details = {"field_errors": fields}
    return error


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


class ProfileDraft(OrganizationRequest):
    name: ProfileName | None = None
    expected_revision: StrictInt = Field(default=0, ge=0)
    profile: ModelOptions | None = None
    api_key: SecretStr | None = None
    credentials: dict[str, SecretStr] = Field(default_factory=dict)
    clear_credentials: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def credentials_are_write_only(self):
        if self.profile is not None:
            profile = self.profile.model_dump(mode="json")
            if public_options(profile) != profile:
                raise ValueError("Put credentials in the write-only credential fields")
        if len(set(self.clear_credentials)) != len(self.clear_credentials):
            raise ValueError("Credential clear fields must be unique")
        return self


class ProfileSave(ProfileDraft):
    name: ProfileName
    profile: ModelOptions


class ProfileTest(ProfileDraft):
    confirm_billable: Literal[True]
    timeout_seconds: float = Field(default=PROBE_DEFAULTS["timeout_seconds"], gt=0, allow_inf_nan=False)
    max_iterations: StrictInt = Field(default=PROBE_DEFAULTS["max_iterations"], gt=0)

    @field_validator("confirm_billable", mode="before")
    @classmethod
    def explicit_consent(cls, value):
        if value is not True:
            raise ValueError("Confirm the billable model check explicitly")
        return value


class CatalogRead(OrganizationRequest):
    provider: str
    query: str = ""
    catalog_provider: str | None = None
    refresh: bool = False


REQUESTS = {"project_read": ProjectRead, "project_save": ProjectSave,
            "profiles_read": OrganizationRequest, "profile_save": ProfileSave, "profile_delete": ProfileDelete,
            "setup_read": OrganizationRequest, "catalog_read": CatalogRead,
            "profile_validate": ProfileDraft, "profile_test": ProfileTest}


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

    def encrypt(self, organization_id, name, credentials: dict[str, str]) -> str:
        if not credentials:
            return ""
        payload = {"version": 2, "organization_id": organization_id, "name": name, "credentials": credentials}
        return self.require().encrypt(json.dumps(payload, separators=(",", ":")).encode()).decode()

    def decrypt(self, organization_id, name, ciphertext) -> dict[str, str]:
        if not ciphertext:
            return {}
        fernet = self.require()
        try:
            payload = json.loads(fernet.decrypt(ciphertext))
            if payload["organization_id"] != organization_id or payload["name"] != name:
                raise ValueError("Mismatched credential identity")
            # Old rows contain one API key. Read them without migration; their
            # next successful save writes the versioned multi-field envelope.
            values = payload.get("credentials") if payload.get("version") == 2 else {"api_key": payload["api_key"]}
            if (not isinstance(values, dict) or any(not isinstance(key, str) or not key
                    or not isinstance(value, str) or not value for key, value in values.items())):
                raise ValueError("Invalid credential envelope")
            return values
        except (InvalidToken, ValueError, TypeError, KeyError):
            raise StoopwatchError("configuration", "The saved model credentials could not be decrypted") from None


class Configuration:
    def __init__(self, settings, store, *, secret_base=None, cipher=None, catalog=None, probe=None):
        self.settings, self.store, self.secret_base = settings, store, secret_base
        self.cipher = cipher or SettingsCipher(settings, secret_base)
        self.catalog = catalog or ModelCatalog(settings.catalog_url, settings.catalog_file)
        self.probe = probe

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

    @staticmethod
    def _options(profile):
        return ModelOptions.model_validate(profile.model_dump(exclude={"api_key", "credentials"}))

    async def project(self, scope) -> ProjectPolicy:
        async with self.store.configuration.session(scope.organization_id) as session:
            configured, _, _ = self._project(scope.organization_id, scope.project_id,
                                             await session.project(scope.project_id))
        if not configured.enabled:
            raise StoopwatchError("forbidden", "This Sentry project is not enabled in Stoopwatch")
        return ProjectPolicy(organization_id=scope.organization_id, project_id=scope.project_id,
                             **configured.model_dump())

    async def model(self, organization_id, name) -> tuple[ModelOptions, dict[str, str]]:
        deployment = self.settings.profiles.get(name)
        if deployment:
            return self._options(deployment), resolve_profile_credentials(deployment, self.secret_base)
        async with self.store.configuration.session(organization_id) as session:
            row = await session.profile(name)
        if not row:
            raise StoopwatchError("configuration", "The selected model profile is no longer available")
        return ModelOptions.model_validate(row["profile"]), self.cipher.decrypt(
            organization_id, name, row["encrypted_api_key"])

    @staticmethod
    def _public_profile(row):
        fields = row.get("credential_fields")
        if fields is None:
            fields = ["api_key"] if row["encrypted_api_key"] else []
        return {"name": row["name"], "source": "database", "revision": row["revision"],
                "profile": public_options(ModelOptions.model_validate(row["profile"]).model_dump(mode="json")),
                "api_key_configured": "api_key" in fields, "credential_fields": fields}

    async def _profiles(self, session):
        profiles = {}
        for name, profile in self.settings.profiles.items():
            fields = set(getattr(profile, "credentials", {}))
            if profile.api_key is not None:
                fields.add("api_key")
            profiles[name] = {"name": name, "source": "deployment", "revision": 0,
                "profile": public_options(self._options(profile).model_dump(mode="json")),
                "api_key_configured": "api_key" in fields, "credential_fields": sorted(fields)}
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

    async def _draft(self, session, payload):
        deployment = self.settings.profiles.get(payload.name)
        if deployment:
            if (payload.profile is not None or payload.credentials or payload.clear_credentials
                    or payload.api_key is not None or payload.expected_revision != 0):
                raise StoopwatchError("forbidden", "Deployment credentials can only test their unchanged deployment profile")
            return self._options(deployment), resolve_profile_credentials(deployment, self.secret_base)
        row = await session.profile(payload.name) if payload.name else None
        session.expect_revision(row, payload.expected_revision)
        if payload.profile is None and row is None:
            raise invalid_fields("Choose a model profile", **{"profile": "Configure a model or select a saved profile."})
        options = payload.profile or ModelOptions.model_validate(row["profile"])
        values = {}
        if row:
            existing = ModelOptions.model_validate(row["profile"])
            if (existing.provider, existing.auth_mode) == (options.provider, options.auth_mode):
                values = self.cipher.decrypt(session.organization_id, payload.name, row["encrypted_api_key"])
        supplied = dict(payload.credentials)
        if payload.api_key is not None:
            if "api_key" in supplied:
                raise invalid_fields("Supply the API key once", **{"credentials.api_key": "Use one API key field."})
            supplied["api_key"] = payload.api_key
        mode = next(mode for mode in get_provider(options.provider).auth_modes if mode["id"] == options.auth_mode)
        permitted = {field["name"] for field in mode["fields"]}
        unsupported = (set(supplied) | set(payload.clear_credentials)) - permitted
        if unsupported:
            raise invalid_fields("Choose credentials for the selected authentication method", **{
                f"credentials.{key}": "This credential does not belong to the selected authentication method." for key in unsupported})
        for key in payload.clear_credentials:
            values.pop(key, None)
        for key, value in supplied.items():
            text = value.get_secret_value().strip()
            if text:
                values[key] = text
        validate_profile(options, values)
        return options, values

    async def _capabilities(self, profile):
        validate_profile(profile)
        try:
            return await self.catalog.resolve(profile)
        except StoopwatchError as error:
            if error.kind in {"model_metadata", "configuration"}:
                field = "profile.max_output_tokens" if "output tokens" in error.safe_message else "profile.model"
                raise invalid_fields(error.safe_message, **{field: error.safe_message}) from None
            raise

    async def _check(self, action, payload):
        async with self.store.configuration.session(payload.organization_id) as session:
            profile, credentials = await self._draft(session, payload)
        facts = await self._capabilities(profile)
        if action == "profile_validate":
            return {"status": "valid", "capabilities": facts, "credential_fields": sorted(credentials)}
        from .probing import probe_model_profile
        started = time.monotonic()
        probe = self.probe or probe_model_profile
        result = await probe(profile, credentials, facts, self.settings.work_root,
                             timeout_seconds=payload.timeout_seconds, max_iterations=payload.max_iterations)
        return {**result, "status": "passed", "capabilities": facts,
                "duration_ms": round((time.monotonic() - started) * 1000)}

    async def handle(self, action, payload, principal, bridge):
        project_id = getattr(payload, "project_id", None)
        write = action in {"project_save", "profile_save", "profile_delete", "profile_validate", "profile_test"}
        await bridge.authorize_settings(principal, payload.organization_id, project_id=project_id, write=write)
        if action == "setup_read":
            return {"providers": provider_catalog(), "probe_defaults": PROBE_DEFAULTS,
                    "encryption_available": self.cipher.fernet is not None}
        if action == "catalog_read":
            return await self.catalog.browse(payload.provider, payload.query, payload.catalog_provider,
                                             refresh=payload.refresh)
        if action in {"profile_validate", "profile_test"}:
            return await self._check(action, payload)
        # Resolve nonsecret metadata before locking organization writes; a catalog
        # network request must not hold the settings mutation lock across pods.
        if action in {"profile_save", "profile_delete"} and payload.name in self.settings.profiles:
            raise StoopwatchError("forbidden", "Deployment model profiles are read-only")
        facts = await self._capabilities(payload.profile) if action == "profile_save" else None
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
                    raise invalid_fields("The project selects an unavailable model profile", profile="Choose an available profile.")
                if not set(payload.settings.mcp_servers) <= {server.name for server in self.settings.mcp_servers}:
                    raise invalid_fields("The project selects an unavailable MCP server", mcp_servers="Choose an available MCP server.")
                await session.save_project(payload.project_id, payload.settings.model_dump(mode="json"),
                                           payload.expected_revision + 1, principal.actor.user_id)
                return await self._project_response(session, payload.project_id)
            if payload.name in self.settings.profiles:
                raise StoopwatchError("forbidden", "Deployment model profiles are read-only")
            row = await session.profile(payload.name)
            session.expect_revision(row, payload.expected_revision)
            if action == "profile_save":
                profile, credentials = await self._draft(session, payload)
                encrypted = self.cipher.encrypt(payload.organization_id, payload.name, credentials)
                await session.save_profile(payload.name, profile.model_dump(mode="json"), encrypted,
                                           principal.actor.user_id, credential_fields=sorted(credentials))
                return {"profile": self._public_profile(await session.profile(payload.name)), "capabilities": facts}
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
