"""One validated configuration for the service, CLI and worker subprocesses."""

import json
import os
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator

from .domain import StoopwatchError, StrictModel


class EnvironmentSecret(StrictModel):
    kind: Literal["env"]
    name: str = Field(min_length=1)


class FileSecret(StrictModel):
    kind: Literal["file"]
    path: Path


SecretReference = Annotated[EnvironmentSecret | FileSecret, Field(discriminator="kind")]


def resolve_secret(reference: SecretReference, base: Path | None = None) -> SecretStr:
    try:
        if isinstance(reference, EnvironmentSecret):
            value = os.environ[reference.name]
        else:
            path = reference.path
            if not path.is_absolute():
                if base is None:
                    raise ValueError("Relative secret paths require file configuration")
                path = base / path
            value = path.read_text().strip()
        if not value:
            raise ValueError("Empty credential")
        return SecretStr(value)
    except (OSError, KeyError, ValueError) as exc:
        raise StoopwatchError("configuration", "A configured credential is unavailable") from exc


def http_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(ord(char) <= 32 for char in value)
    ):
        raise ValueError("An HTTP(S) URL without embedded credentials is required")
    _ = parsed.port
    return value.rstrip("/")


class ModelOptions(StrictModel):
    """Shared nonsecret model configuration for deployment and UI profiles."""
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    base_url: str | None = None
    auth_mode: str = "api_key"
    provider_options: dict[str, Any] = Field(default_factory=dict)
    api_mode: Literal["chat", "responses"] = "chat"
    catalog_provider: str | None = None
    catalog_model: str | None = None
    context_window: int | None = Field(default=None, gt=0)
    output_limit: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)
    max_iterations: int | None = Field(default=None, gt=0)
    output_validation_retries: int = Field(default=2, ge=0)
    timeout_seconds: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    settings: dict[str, Any] = Field(default_factory=dict)
    sdk_profile: dict[str, Any] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def valid_endpoint(cls, value: str | None) -> str | None:
        return http_url(value) if value else None

    @model_validator(mode="after")
    def valid_provider(self) -> "ModelOptions":
        from .providers import validate_profile
        validate_profile(self)
        return self


class ModelProfile(ModelOptions):
    credentials: dict[str, SecretReference] = Field(default_factory=dict)


class MCPServer(StrictModel):
    name: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]*$")
    transport: Literal["stdio", "http"]
    command: list[str] | None = None
    url: str | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    secrets: dict[str, SecretReference] = Field(default_factory=dict)
    headers: dict[str, SecretReference] = Field(default_factory=dict)
    tools: list[str] | None = None
    read_only: bool = False
    stages: list[Literal["investigate", "refine"]] = Field(
        default_factory=lambda: ["investigate", "refine"])

    @model_validator(mode="after")
    def valid_transport(self) -> "MCPServer":
        if not self.read_only:
            raise ValueError("Hunch MCP servers must explicitly be read_only")
        if self.transport == "stdio":
            if not self.command or self.url is not None or self.headers:
                raise ValueError("stdio MCP requires argv and no URL or HTTP headers")
        elif self.url is None or self.command is not None or self.environment or self.secrets:
            raise ValueError("HTTP MCP requires a URL and no subprocess configuration")
        else:
            http_url(self.url)
        return self


class RepositoryPolicy(StrictModel):
    repository_id: int = Field(gt=0)
    branch: str | None = None
    verification_commands: list[str] = Field(default_factory=list)


class ProjectConfiguration(StrictModel):
    enabled: bool = True
    profile: str | None = None
    stage_profiles: dict[Literal["investigate", "refine"], str] = Field(default_factory=dict)
    instructions: str = ""
    repositories: list[RepositoryPolicy] = Field(default_factory=list)
    use_linked_repositories: bool = True
    mcp_servers: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_repositories(self) -> "ProjectConfiguration":
        if self.enabled and not self.profile:
            raise ValueError("Enabled projects require a default model profile")
        identifiers = [repo.repository_id for repo in self.repositories]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("Project repository IDs must be unique")
        return self


class ProjectPolicy(ProjectConfiguration):
    organization_id: int = Field(gt=0)
    project_id: int = Field(gt=0)


class SentrySettings(StrictModel):
    base_url: str
    signing_secrets: list[SecretReference] = Field(min_length=1)
    scm_rpc_secret: SecretReference
    rpc_secret: SecretReference
    git_private_key: SecretReference
    timeout_seconds: float = Field(default=30, gt=0)

    _url = field_validator("base_url")(http_url)


class Settings(StrictModel):
    schema_version: Literal[2] = 2
    database: SecretReference
    sentry: SentrySettings
    profiles: dict[str, ModelProfile] = Field(default_factory=dict)
    projects: list[ProjectPolicy] = Field(default_factory=list)
    settings_encryption_key: SecretReference | None = None
    mcp_servers: list[MCPServer] = Field(default_factory=list)
    work_root: Path = Path("/tmp/stoopwatch")
    catalog_url: str = "https://models.dev/api.json"
    catalog_file: Path | None = None
    host: str = "0.0.0.0"
    port: int = Field(default=3000, gt=0, le=65535)
    worker_concurrency: int = Field(default=1, gt=0)
    lease_seconds: int = Field(default=60, ge=10)
    poll_seconds: float = Field(default=1, gt=0)
    history_retention_days: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    maintenance_interval_seconds: float = Field(default=300, gt=0, allow_inf_nan=False)
    error_dsn: SecretReference | None = None
    environment: str = "production"
    release: str | None = None

    @field_validator("history_retention_days", mode="before")
    @classmethod
    def explicit_retention_period(cls, value):
        if isinstance(value, bool):
            raise ValueError("Choose a retention period in days, or null to disable retention")
        return value

    @model_validator(mode="after")
    def validate_references(self) -> "Settings":
        names = [server.name for server in self.mcp_servers]
        if len(names) != len(set(names)):
            raise ValueError("MCP server names must be unique")
        projects = [(project.organization_id, project.project_id) for project in self.projects]
        if len(projects) != len(set(projects)):
            raise ValueError("Project policies must be unique")
        for project in self.projects:
            if any(name is not None and name not in self.profiles
                   for name in [project.profile, *project.stage_profiles.values()]):
                raise ValueError("Project references an unknown model profile")
            if any(name not in names for name in project.mcp_servers):
                raise ValueError("Project references an unknown MCP server")
        if not self.work_root.is_absolute():
            raise ValueError("work_root must be an absolute writable scratch path")
        return self

def _deployment_environment(settings: Settings) -> Settings:
    """Deployment environment overrides JSON; retain secret references, not DSNs."""
    overrides = {}
    for field, names in {
        "error_dsn": ("STOOPWATCH_ERROR_DSN", "SENTRY_DSN"),
        "environment": ("STOOPWATCH_ENVIRONMENT", "SENTRY_ENVIRONMENT"),
        "release": ("STOOPWATCH_RELEASE", "SENTRY_RELEASE"),
    }.items():
        name = next((name for name in names if name in os.environ), None)
        if name is not None:
            value = os.environ[name]
            if field == "error_dsn":
                overrides[field] = EnvironmentSecret(kind="env", name=name) if value else None
            else:
                overrides[field] = value
    for field, name in {"history_retention_days": "STOOPWATCH_HISTORY_RETENTION_DAYS",
                        "maintenance_interval_seconds": "STOOPWATCH_MAINTENANCE_INTERVAL_SECONDS",
                        "work_root": "STOOPWATCH_WORK_ROOT"}.items():
        if name in os.environ:
            overrides[field] = None if field == "history_retention_days" and not os.environ[name] else os.environ[name]
    return Settings.model_validate({**settings.model_dump(), **overrides})


def load_settings(path: str | None = None) -> tuple[Settings, Path | None]:
    inline = os.environ.get("STOOPWATCH_CONFIG_JSON")
    configured_path = path or os.environ.get("STOOPWATCH_CONFIG")
    if inline is not None and configured_path is not None:
        raise StoopwatchError("configuration", "Choose JSON environment configuration or a configuration file")
    if inline is not None:
        return _deployment_environment(Settings.model_validate_json(inline)), None
    source = Path(configured_path or "stoopwatch.json").resolve()
    return _deployment_environment(Settings.model_validate(json.loads(source.read_text()))), source.parent
