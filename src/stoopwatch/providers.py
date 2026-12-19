"""SDK-discovered providers with configuration shared by the UI and workers.

PydanticAI owns adapter discovery and class resolution; these definitions add
Hunch forms, endpoint presets and explicit unsupported-feature explanations.
Only explicit credentials cross the worker's private pipe. Native SDK providers own
protocol details; this module owns their deployment-facing configuration contract.
"""
from __future__ import annotations

import contextlib
import importlib
import inspect
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import cache
from typing import Any

from .domain import StoopwatchError
from .provider_discovery import discover_providers


def _field(name: str, label: str, kind: str = "text", *, required: bool = False,
           help: str = "", default: Any = None, choices: tuple[str, ...] = ()) -> dict:
    value = {"name": name, "label": label, "type": kind, "required": required,
             "help": help, "default": default, "placeholder": ""}
    if choices:
        value["options"] = [{"value": item, "label": item.replace("_", " ").title()} for item in choices]
    return value


def _auth(identifier: str, label: str, *fields: dict, description: str = "") -> dict:
    return {"id": identifier, "label": label, "description": description, "fields": list(fields)}


_API_KEY = _auth("api_key", "API key", _field("api_key", "API key", "password", required=True))
_NO_AUTH = _auth("none", "No authentication", description="For a trusted, unauthenticated local endpoint.")
_AWS_KEYS = _auth("aws_keys", "AWS access keys",
    _field("aws_access_key_id", "Access key ID", "password", required=True),
    _field("aws_secret_access_key", "Secret access key", "password", required=True),
    _field("aws_session_token", "Session token", "password", help="Required for temporary credentials; rotate before expiry."))
_COMMON_SETTINGS = (
    {**_field("temperature", "Temperature", "number", help="Leave blank for the model's default."), "min": 0, "step": 0.1},
    {**_field("top_p", "Top P", "number"), "min": 0, "max": 1, "step": 0.05},
)
_REASONING = _field("openai_reasoning_effort", "Reasoning effort", "select",
                   choices=("none", "minimal", "low", "medium", "high", "xhigh"))


@dataclass(frozen=True)
class ProviderDefinition:
    id: str
    label: str
    family: str
    sdk_provider: str
    default_base_url: str | None = None
    description: str = ""
    catalog_ids: tuple[str, ...] = ()
    auth_modes: tuple[dict, ...] = field(default_factory=lambda: (_API_KEY,))
    option_fields: tuple[dict, ...] = ()
    setting_fields: tuple[dict, ...] = _COMMON_SETTINGS
    api_modes: tuple[str, ...] = ("chat",)
    base_url_required: bool = False
    base_url_supported: bool = True
    model_label: str = "Model ID"
    model_help: str = "The identifier sent to this provider."
    catalog_selection_sets_model: bool = True
    unavailable_reason: str | None = None

    @property
    def available(self) -> bool:
        return self.unavailable_reason is None

    def public(self) -> dict:
        return {"id": self.id, "label": self.label, "description": self.description or f"PydanticAI {self.label} provider.",
                "family": self.family, "model_label": self.model_label, "model_help": self.model_help,
                "catalog_selection_sets_model": self.catalog_selection_sets_model, "default_base_url": self.default_base_url,
                "base_url_required": self.base_url_required, "base_url_supported": self.base_url_supported,
                "api_modes": [{"value": mode, "label": "Responses API" if mode == "responses" else
                               "Chat completions" if self.family == "openai" else "Native API"} for mode in self.api_modes],
                "auth_modes": list(self.auth_modes), "option_fields": list(self.option_fields),
                "setting_fields": list(self.setting_fields), "catalog_ids": list(self.catalog_ids),
                "available": self.available, "unavailable_reason": self.unavailable_reason}


def _compatible(identifier: str, label: str, sdk: str, endpoint: str | None, **kwargs: Any) -> ProviderDefinition:
    return ProviderDefinition(identifier, label, "openai", sdk, endpoint,
                              catalog_ids=(identifier,), **kwargs)


_PROVIDER_OPTIONS = [
    _compatible("openai", "OpenAI", "openai", "https://api.openai.com/v1",
                api_modes=("chat", "responses"), setting_fields=(*_COMMON_SETTINGS, _REASONING)),
    _compatible("openai-compatible", "OpenAI-compatible endpoint", "openai", None,
                base_url_required=True, api_modes=("chat", "responses"), auth_modes=(_API_KEY, _NO_AUTH),
                description="Custom gateways and local servers implementing OpenAI tool calling.",
                setting_fields=(*_COMMON_SETTINGS, _REASONING)),
    ProviderDefinition("anthropic", "Anthropic", "anthropic", "anthropic", "https://api.anthropic.com",
                       catalog_ids=("anthropic",)),
    ProviderDefinition("google", "Google Gemini", "google", "google", "https://generativelanguage.googleapis.com",
                       catalog_ids=("google",)),
    ProviderDefinition("google-vertex", "Google Vertex AI", "google", "google-cloud",
        catalog_ids=("google-vertex",), auth_modes=(
            _auth("service_account", "Service account JSON", _field("service_account_json", "Service account JSON", "textarea", required=True),
                  description="Stored encrypted; refreshed by Google's authentication library."),
        ), option_fields=(_field("project", "Google Cloud project", required=True),
                          _field("location", "Location", required=True, help="Choose a location where your model is available, such as us-central1."))),
    ProviderDefinition("google-vertex-express", "Google Vertex AI Express", "google", "google-cloud",
        catalog_ids=("google-vertex",), description="Vertex AI Express Mode using an API key; no cloud project credentials required."),
    ProviderDefinition("google-interactions", "Google Interactions", "google-interactions", "google",
        "https://generativelanguage.googleapis.com", catalog_ids=("google",),
        description="Google's stateless Interactions API through PydanticAI, with server storage disabled."),
    ProviderDefinition("cloudflare", "Cloudflare Workers AI", "cloudflare", "cloudflare",
        catalog_ids=("cloudflare-workers-ai",), option_fields=(_field("account_id", "Cloudflare account ID",
            help="Required unless you supply a custom account-scoped endpoint."),)),
    ProviderDefinition("gateway", "Pydantic AI Gateway", "gateway", "gateway",
        api_modes=("chat", "responses"), option_fields=(
            _field("upstream_provider", "Upstream API", "select", required=True, default="openai",
                   choices=("openai", "anthropic", "google", "google-cloud", "groq", "bedrock")),
            _field("route", "Gateway route", help="Optional custom gateway route.")),
        description="Use a Pydantic AI Gateway API key; the upstream API determines the native model adapter."),
    ProviderDefinition("bedrock-mantle", "Amazon Bedrock Mantle", "bedrock-mantle", "bedrock-mantle",
        api_modes=("responses", "chat"), catalog_ids=("amazon-bedrock",), auth_modes=(_API_KEY, _AWS_KEYS),
        option_fields=(_field("region_name", "AWS region", required=True),),
        description="Native Mantle model routing using a Bedrock API key or explicit AWS credentials."),
    ProviderDefinition("bedrock", "Amazon Bedrock", "bedrock", "bedrock", catalog_ids=("amazon-bedrock",),
        auth_modes=(_API_KEY, _AWS_KEYS),
        option_fields=(_field("region_name", "AWS region", required=True, help="For example us-east-1."),)),
    _compatible("azure", "Azure OpenAI", "azure", None, base_url_required=True,
                model_label="Deployment name", model_help="Your Azure deployment name; choose its underlying model in the catalog separately.",
                catalog_selection_sets_model=False,
                api_modes=("chat", "responses"),
                option_fields=(_field("api_version", "API version", required=True, help="Use the API version enabled on your Azure deployment."),),
                auth_modes=(_API_KEY, _auth("entra_token", "Microsoft Entra token",
                    _field("azure_ad_token", "Access token", "password", required=True))),
                setting_fields=(*_COMMON_SETTINGS, _REASONING)),
    ProviderDefinition("groq", "Groq", "groq", "groq", "https://api.groq.com", catalog_ids=("groq",)),
    ProviderDefinition("mistral", "Mistral", "mistral", "mistral", "https://api.mistral.ai", catalog_ids=("mistral",)),
    ProviderDefinition("cohere", "Cohere", "cohere", "cohere", "https://api.cohere.com", catalog_ids=("cohere",)),
    ProviderDefinition("huggingface", "Hugging Face", "huggingface", "huggingface", catalog_ids=("huggingface",),
        option_fields=(_field("provider_name", "Inference provider", help="Leave blank for automatic routing."),)),
    ProviderDefinition("openrouter", "OpenRouter", "openrouter", "openrouter", "https://openrouter.ai/api/v1",
        catalog_ids=("openrouter",), option_fields=(_field("app_url", "Application URL"), _field("app_title", "Application title"))),
    ProviderDefinition("xai", "xAI", "xai", "xai", catalog_ids=("xai",), base_url_supported=False,
        option_fields=(_field("api_host", "gRPC API host", help="Leave blank for the xAI SDK default."),)),
    *[_compatible(*row) for row in (
        ("otari", "Otari", "otari", "https://api.otari.ai/api/v1"),
        ("stav", "Stav", "stav", "https://api.stav.ai/v1"),
        ("deepseek", "DeepSeek", "deepseek", "https://api.deepseek.com"),
        ("alibaba", "Alibaba", "alibaba", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
        ("fireworks", "Fireworks AI", "fireworks", "https://api.fireworks.ai/inference/v1"),
        ("together", "Together AI", "together", "https://api.together.xyz/v1"),
        ("moonshotai", "Moonshot AI", "moonshotai", "https://api.moonshot.ai/v1"),
        ("sambanova", "SambaNova", "sambanova", "https://api.sambanova.ai/v1"),
        ("nebius", "Nebius", "nebius", "https://api.studio.nebius.com/v1"),
        ("ovhcloud", "OVHcloud", "ovhcloud", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1"),
        ("github", "GitHub Models", "github", "https://models.github.ai/inference"),
        ("vercel", "Vercel AI Gateway", "vercel", "https://ai-gateway.vercel.sh/v1"),
        ("cerebras", "Cerebras", "cerebras", "https://api.cerebras.ai/v1"),
        ("crusoe", "Crusoe", "crusoe", "https://api.inference.crusoecloud.com/v1"),
        ("meta", "Meta", "meta", "https://api.meta.ai/v1"),
        ("zai", "Z.ai", "zai", "https://api.z.ai/api/paas/v4"),
        ("zai-coding-plan", "Z.ai Coding Plan", "zai", "https://api.z.ai/api/coding/paas/v4"),
    )],
    _compatible("ollama", "Ollama", "ollama", "http://localhost:11434/v1", auth_modes=(_NO_AUTH, _API_KEY)),
    _compatible("vllm", "vLLM", "vllm", "http://localhost:8000/v1", auth_modes=(_NO_AUTH, _API_KEY)),
    _compatible("litellm", "LiteLLM proxy", "litellm", None, base_url_required=True,
                auth_modes=(_API_KEY, _NO_AUTH)),
    _compatible("heroku", "Heroku", "heroku", None, base_url_required=True),
    _compatible("snowflake", "Snowflake Cortex", "snowflake", None, base_url_required=True,
        description="Use your Snowflake Cortex OpenAI-compatible endpoint and a programmatic access token."),
    *[ProviderDefinition(identifier, label, "unavailable", "", base_url_supported=False,
        unavailable_reason=reason) for identifier, label, reason in (
            ("system-one", "System One", "Decision models answer typed questions without generating text; they cannot produce Hunch investigation briefs."),
            ("typesafe", "TypeSafe", "TypeSafe Jev is a decision model without generated text output; Hunch requires a generative tool-calling model."),
            ("google-decisions", "Google Decisions API", "Decision APIs answer typed questions without generating text; choose a generative provider for Hunch briefs."),
            ("openai-decisions", "OpenAI Decisions API", "Decision APIs answer typed questions without generating text; choose a generative provider for Hunch briefs."),
            ("openrouter-decisions", "OpenRouter Decisions API", "Decision APIs answer typed questions without generating text; choose a generative provider for Hunch briefs."),
            ("cloudflare-decisions", "Cloudflare Decisions API", "Decision APIs answer typed questions without generating text; choose a generative provider for Hunch briefs."),
        )],
    *[ProviderDefinition(identifier, label, "subscription", "", base_url_supported=False,
        unavailable_reason="Interactive subscription sign-in and token renewal are not implemented. Use an API provider instead.")
        for identifier, label in (("openai-chatgpt", "ChatGPT subscription"), ("openai-codex", "Codex subscription"),
                                  ("github-copilot", "GitHub Copilot subscription"))],
]
_PROVIDER_OPTIONS = [replace(provider, unavailable_reason="GitHub Models was retired on July 30, 2026; its inference API is no longer available.")
              if provider.id == "github" else provider for provider in _PROVIDER_OPTIONS]


@cache
def _registry() -> dict[str, ProviderDefinition]:
    """Overlay Hunch configuration on the SDK's installed-provider inventory.

    Profile IDs remain stable (including endpoint variants such as Coding Plan).
    SDK aliases collapse to one adapter; newly discovered adapters stay visible
    even before Hunch has configuration and runtime handling for them.
    """
    installed = discover_providers()
    names = {name for provider in installed for name in provider.names}
    definitions = {}
    covered = set()
    for provider in _PROVIDER_OPTIONS:
        sdk_name = "gateway/openai" if provider.sdk_provider == "gateway" else provider.sdk_provider
        covered.update((provider.id, sdk_name))
        present = sdk_name in names
        if provider.family == "gateway":
            upstream = next(option for option in provider.option_fields if option["name"] == "upstream_provider")
            choices = [option for option in upstream["options"] if option["value"] in names]
            default = upstream["default"] if upstream["default"] in names else choices[0]["value"] if choices else None
            provider = replace(provider,
                api_modes=provider.api_modes if "openai" in names else ("chat",),
                option_fields=tuple({**option, "options": choices, "default": default}
                    if option["name"] == "upstream_provider" else option for option in provider.option_fields))
            present = present and bool(choices)
        if provider.available and not present:
            provider = replace(provider, unavailable_reason=
                "The PydanticAI adapter dependencies are not installed. Install Stoopwatch's agent extra in the service image.")
        definitions[provider.id] = provider
    for provider in installed:
        if covered.intersection(provider.names):
            continue
        identifier = next((name for name in provider.names if name[0].islower()), provider.names[0])
        definitions[identifier] = ProviderDefinition(identifier, provider.class_key, "unavailable", "", base_url_supported=False,
            description="Discovered from the installed PydanticAI provider schema.",
            unavailable_reason="This PydanticAI adapter does not yet have Hunch configuration and runtime support.")
    return definitions


def provider_catalog() -> list[dict]:
    return [provider.public() for provider in _registry().values()]


def get_provider(identifier: str) -> ProviderDefinition:
    try:
        return _registry()[identifier]
    except KeyError:
        error = StoopwatchError("configuration", "The selected model provider is not supported")
        error.details = {"field_errors": {"provider": "Choose a supported provider"}}
        raise error from None


def validate_profile(profile: Any, credentials: Mapping[str, str] | None = None) -> None:
    definition = get_provider(profile.provider)
    errors: dict[str, str] = {}
    if not definition.available:
        errors["provider"] = definition.unavailable_reason or "Provider unavailable"
    if profile.provider == "cloudflare" and not profile.base_url and not profile.provider_options.get("account_id"):
        errors["provider_options.account_id"] = "Enter an account ID or an account-scoped endpoint"
    if profile.provider == "huggingface" and profile.base_url and profile.provider_options.get("provider_name"):
        errors["provider_options.provider_name"] = "Choose an inference provider or a custom endpoint, not both"
    if profile.provider == "openrouter" and "/" not in profile.model:
        errors["model"] = "Use an upstream provider/model identifier, such as anthropic/claude-sonnet-4.5"
    if profile.provider == "gateway" and profile.api_mode == "responses" and profile.provider_options.get("upstream_provider", "openai") != "openai":
        errors["api_mode"] = "Responses is available only with the OpenAI upstream API"
    if profile.api_mode not in definition.api_modes:
        errors["api_mode"] = "Choose an API supported by this provider"
    if definition.base_url_required and not profile.base_url:
        errors["base_url"] = "An endpoint URL is required"
    if not definition.base_url_supported and profile.base_url:
        errors["base_url"] = "This provider uses its native connection settings"
    modes = {mode["id"]: mode for mode in definition.auth_modes}
    if profile.auth_mode not in modes:
        errors["auth_mode"] = "Choose an authentication method supported by this provider"
    fields = {item["name"]: item for item in definition.option_fields}
    for name in profile.provider_options.keys() - fields.keys():
        errors[f"provider_options.{name}"] = "Unknown provider option"
    for name, option in fields.items():
        value = profile.provider_options.get(name, option.get("default"))
        if option["required"] and (value is None or value == ""):
            errors[f"provider_options.{name}"] = "This field is required"
        elif value is not None and not isinstance(value, str):
            errors[f"provider_options.{name}"] = "Enter a text value"
        elif value is not None and option.get("options") and value not in {item["value"] for item in option["options"]}:
            errors[f"provider_options.{name}"] = "Choose one of the supported values"
    if credentials is not None and profile.auth_mode in modes:
        credential_fields = {item["name"]: item for item in modes[profile.auth_mode]["fields"]}
        for name in credentials.keys() - credential_fields.keys():
            errors[f"credentials.{name}"] = "This credential does not belong to the selected authentication method"
        for name, option in credential_fields.items():
            if option["required"] and not credentials.get(name):
                errors[f"credentials.{name}"] = "This credential is required"
        if value := credentials.get("service_account_json"):
            try:
                parsed = json.loads(value)
                if not isinstance(parsed, dict) or parsed.get("type") != "service_account":
                    raise ValueError
                # Parsing the signing key validates its format without sending a request.
                from google.oauth2.service_account import Credentials
                Credentials.from_service_account_info(parsed)
            except (ValueError, TypeError, KeyError):
                errors["credentials.service_account_json"] = "Enter a valid Google service account JSON document"
    if errors:
        error = StoopwatchError("configuration", "The model profile requires attention")
        error.details = {"field_errors": errors}
        raise error


def resolve_profile_credentials(profile: Any, base: Any = None) -> dict[str, str]:
    from .config import resolve_secret
    credentials = {name: resolve_secret(reference, base).get_secret_value()
                   for name, reference in profile.credentials.items()}
    validate_profile(profile, credentials)
    return credentials


def runtime_model(profile: Any, credentials: Mapping[str, str], facts: Mapping[str, Any]) -> dict:
    validate_profile(profile, credentials)
    return {**profile.model_dump(exclude={"credentials"}), **facts, "credentials": dict(credentials)}


def _single_attempt_provider(factory: Any, *args: Any, **kwargs: Any) -> Any:
    # Botocore's documented client-construction option covers native bearer-token
    # and gateway clients, which PydanticAI does not accept a Config object for.
    # This synchronous scope never places credentials in the environment.
    previous = os.environ.get("AWS_MAX_ATTEMPTS")
    try:
        os.environ["AWS_MAX_ATTEMPTS"] = "1"
        return factory(*args, **kwargs)
    finally:
        if previous is None:
            os.environ.pop("AWS_MAX_ATTEMPTS", None)
        else:
            os.environ["AWS_MAX_ATTEMPTS"] = previous


class ModelResources:
    """Close injected SDK clients; the Agent context manages native provider clients."""
    def __init__(self, *clients: Any):
        self.clients = list(clients)
        self.stack = contextlib.AsyncExitStack()

    async def close(self) -> None:
        await self.stack.aclose()
        for client in reversed(self.clients):
            close = getattr(client, "aclose", None) or getattr(client, "close", None)
            if close is not None:
                result = close()
                if inspect.isawaitable(result):
                    await result


async def build_model(config: dict[str, Any]) -> tuple[Any, ModelResources, dict[str, Any]]:
    resources = ModelResources()
    try:
        return await _build_model(config, resources)
    except BaseException:
        await resources.close()
        raise


async def _build_model(config: dict[str, Any], resources: ModelResources) -> tuple[Any, ModelResources, dict[str, Any]]:
    from .config import ModelOptions
    definition = get_provider(config["provider"])
    credentials = config.get("credentials", {})
    options = ModelOptions.model_validate({key: value for key, value in config.items() if key in ModelOptions.model_fields})
    validate_profile(options, credentials)
    if type(config.get("context_window")) is not int or type(config.get("output_limit")) is not int:
        raise StoopwatchError("invalid_request", "Detected model capacities are required")
    output = config.get("max_output_tokens") or config["output_limit"]
    if output <= 0 or output > config["output_limit"]:
        raise StoopwatchError("invalid_request", "The configured output limit exceeds model capacity")
    settings = {**options.settings, "max_tokens": output, "max_retries": 0}
    if options.timeout_seconds is not None:
        settings["timeout"] = options.timeout_seconds
    endpoint = options.base_url or definition.default_base_url
    provider_options = {item["name"]: options.provider_options.get(item["name"], item.get("default"))
                        for item in definition.option_fields}
    provider_options = {key: value for key, value in provider_options.items() if value is not None and value != ""}
    from pydantic_ai.providers import infer_provider_class
    from pydantic_ai.providers.gateway import gateway_provider
    provider_class = gateway_provider if definition.family == "gateway" else infer_provider_class(definition.sdk_provider)
    clients = resources.clients
    key = credentials.get("api_key")
    kwargs: dict[str, Any] = {"api_key": key, **provider_options}
    if endpoint:
        kwargs["base_url"] = endpoint
    if definition.family in {"openai", "openrouter"}:
        from openai import AsyncAzureOpenAI, AsyncOpenAI
        client_options = {"max_retries": 0, "timeout": options.timeout_seconds}
        if options.provider == "azure":
            client = AsyncAzureOpenAI(azure_endpoint=endpoint, api_version=provider_options["api_version"],
                api_key=key, azure_ad_token=credentials.get("azure_ad_token"), **client_options)
        else:
            client = AsyncOpenAI(base_url=endpoint, api_key=key or "not-required", **client_options)
        clients.append(client)
        kwargs = {"openai_client": client}
        if options.provider == "openrouter":
            kwargs.update(provider_options)
    elif definition.family == "anthropic":
        from anthropic import AsyncAnthropic
        client = AsyncAnthropic(api_key=key, base_url=endpoint, max_retries=0, timeout=options.timeout_seconds)
        clients.append(client)
        kwargs = {"anthropic_client": client}
    elif definition.family == "groq":
        from groq import AsyncGroq
        client = AsyncGroq(api_key=key, base_url=endpoint, max_retries=0, timeout=options.timeout_seconds)
        clients.append(client)
        kwargs = {"groq_client": client}
    elif definition.family == "cohere":
        import httpx
        from cohere import AsyncClientV2
        http_client = httpx.AsyncClient(timeout=options.timeout_seconds, trust_env=False)
        clients.append(http_client)
        client = AsyncClientV2(api_key=key, base_url=endpoint, timeout=options.timeout_seconds, httpx_client=http_client)
        kwargs = {"cohere_client": client}
    elif options.provider == "google-vertex" and options.auth_mode == "service_account":
        from google.oauth2.service_account import Credentials
        kwargs.pop("api_key", None)
        kwargs["credentials"] = Credentials.from_service_account_info(json.loads(credentials["service_account_json"]),
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
    elif definition.family == "bedrock-mantle":
        kwargs.update(credentials)
    elif definition.family == "bedrock" and options.auth_mode == "aws_keys":
        import boto3
        from botocore.config import Config
        client = boto3.client("bedrock-runtime", **credentials, endpoint_url=endpoint,
            region_name=provider_options["region_name"],
            config=Config(retries={"total_max_attempts": 1}, **({"read_timeout": options.timeout_seconds} if options.timeout_seconds else {})))
        clients.append(client)
        kwargs = {"bedrock_client": client}
    elif definition.family == "xai":
        from xai_sdk import AsyncClient
        client = AsyncClient(api_key=key, **provider_options, timeout=options.timeout_seconds,
            channel_options=[("grpc.enable_retries", 0), ("grpc.service_config", "{}")])
        clients.append(client)
        kwargs = {"xai_client": client}
    elif definition.family == "huggingface":
        from huggingface_hub import AsyncInferenceClient
        client = AsyncInferenceClient(base_url=endpoint, api_key=key,
            provider=provider_options.get("provider_name"), timeout=options.timeout_seconds)
        clients.append(client)
        kwargs = {"hf_client": client, "api_key": key}
    if definition.family == "gateway":
        provider = _single_attempt_provider(provider_class, provider_options["upstream_provider"],
            api_key=key, base_url=endpoint, route=provider_options.get("route"))
        if provider_options["upstream_provider"] == "bedrock":
            clients.append(provider.client)
    else:
        if definition.family in {"google", "google-interactions"}:
            from google.genai.types import HttpRetryOptions
            kwargs["retry_options"] = HttpRetryOptions(attempts=1)
        provider = _single_attempt_provider(provider_class, **kwargs) if definition.family == "bedrock" else provider_class(**kwargs)
        if definition.family == "bedrock" and options.auth_mode == "api_key":
            clients.append(provider.client)
    await resources.stack.enter_async_context(provider)
    model_modules = {"openai": ("openai", "OpenAIResponsesModel" if options.api_mode == "responses" else "OpenAIChatModel"),
        "anthropic": ("anthropic", "AnthropicModel"), "google": ("google", "GoogleModel"),
        "bedrock": ("bedrock", "BedrockConverseModel"), "groq": ("groq", "GroqModel"),
        "mistral": ("mistral", "MistralModel"), "cohere": ("cohere", "CohereModel"),
        "huggingface": ("huggingface", "HuggingFaceModel"), "openrouter": ("openrouter", "OpenRouterModel"),
        "xai": ("xai", "XaiModel"), "google-interactions": ("google_interactions", "GoogleInteractionsModel"),
        "cloudflare": ("cloudflare", "CloudflareChatModel"),
        "bedrock-mantle": ("bedrock_mantle", "BedrockMantleResponsesModel" if options.api_mode == "responses" else "BedrockMantleChatModel")}
    family = definition.family
    if family == "gateway":
        family = provider_options["upstream_provider"]
        if family == "google-cloud":
            family = "google"
    module, name = model_modules[family]
    factory = getattr(importlib.import_module(f"pydantic_ai.models.{module}"), name)
    model = factory(options.model, provider=provider, profile=options.sdk_profile or None)
    # These policies are configured on native clients where the model adapter
    # does not accept them; avoid emitting misleading SDK warnings on every run.
    for setting in {"max_retries", "timeout"} & model.unsupported_settings:
        settings.pop(setting, None)
    return model, resources, settings
