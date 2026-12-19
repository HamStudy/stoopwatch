"""Catalog browsing and provider-specific facts without invented model capacities."""

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import ModelOptions
from .domain import StoopwatchError
from .providers import get_provider


def _endpoint_score(endpoint: str | None, catalog_endpoint: str | None) -> int:
    if not endpoint or not catalog_endpoint:
        return 0
    target, origin = urlsplit(endpoint), urlsplit(catalog_endpoint)
    path = origin.path.rstrip("/")
    return len(path) + 1 if (origin.scheme, origin.netloc) == (target.scheme, target.netloc) and (
        target.path == path or target.path.startswith(path + "/")) else 0


class ModelCatalog:
    def __init__(self, url: str, path: Path | None = None, client: httpx.AsyncClient | None = None):
        self.url, self.path, self.client = url, path, client
        self._catalog: dict[str, Any] | None = None

    @property
    def source(self):
        return "catalog-file" if self.path else self.url

    async def browse(self, provider: str, query: str = "", catalog_provider: str | None = None, *, refresh=False):
        definition = get_provider(provider)
        try:
            catalog = await self.load(refresh=refresh)
        except StoopwatchError as error:
            return {"models": [], "catalog_providers": [], "source": self.source, "available": False,
                    "warning": error.safe_message}
        entries = {key: entry for key, entry in catalog.items() if isinstance(entry, dict)
                   and isinstance(entry.get("models"), dict)}
        providers = [{"id": key, "name": entry.get("name", key)} for key, entry in sorted(entries.items())]
        # Generic/local endpoints may serve any model family. Native services use
        # their own catalog records, with an explicit override for gateways.
        generic = provider in {"openai-compatible", "ollama", "vllm", "litellm", "azure", "heroku", "snowflake"}
        selected = {catalog_provider} if catalog_provider else set(entries) if generic else set(definition.catalog_ids)
        query = query.casefold().strip()
        models = []
        for provider_id, entry in entries.items():
            if provider_id not in selected:
                continue
            for identifier, model in entry["models"].items():
                if not isinstance(model, dict):
                    continue
                name = model.get("name", identifier)
                if query and query not in f"{identifier} {name} {provider_id}".casefold():
                    continue
                limits = model.get("limit") if isinstance(model.get("limit"), dict) else {}
                modalities = model.get("modalities") if isinstance(model.get("modalities"), dict) else {}
                models.append({"id": identifier, "name": name, "catalog_provider": provider_id,
                    "catalog_model": identifier, "context_window": limits.get("context"),
                    "output_limit": limits.get("output"), "tool_call": model.get("tool_call"),
                    "reasoning": model.get("reasoning"), "input_modalities": modalities.get("input", []),
                    "output_modalities": modalities.get("output", []), "cost": model.get("cost", {})})
        models.sort(key=lambda model: (str(model["name"]).casefold(), model["catalog_provider"], model["id"]))
        return {"models": models, "catalog_providers": providers, "source": self.source, "available": True}

    async def resolve(self, profile: ModelOptions) -> dict[str, Any]:
        definition = get_provider(profile.provider)
        record: dict[str, Any] = {}
        selected_provider = profile.catalog_provider
        model_id = profile.catalog_model or profile.model
        complete = profile.context_window is not None and profile.output_limit is not None
        # Explicit catalog selection is validated even when the browser also
        # filled capacities. Custom models with explicit limits remain offline.
        use_catalog = not complete or selected_provider is not None or profile.catalog_model is not None
        if use_catalog:
            # Browsing may reuse a local snapshot, but admission must use current
            # metadata. Otherwise a UI refresh on one pod can save a model that
            # another worker's indefinitely cached catalog cannot resolve.
            catalog = await self.load(refresh=True)
            matches = []
            endpoint = profile.base_url or definition.default_base_url
            for provider, entry in catalog.items():
                if (not isinstance(entry, dict) or not isinstance(entry.get("models"), dict)
                        or model_id not in entry["models"]):
                    continue
                if selected_provider is not None and provider != selected_provider:
                    continue
                score = _endpoint_score(endpoint, entry.get("api"))
                matches.append((score, provider, entry["models"][model_id]))
            if matches and selected_provider is None:
                best = max(item[0] for item in matches)
                if best > 0:
                    matches = [item for item in matches if item[0] == best]
                elif profile.base_url is None or profile.base_url == definition.default_base_url:
                    matches = [item for item in matches if item[1] in definition.catalog_ids]
            if len(matches) != 1 or not isinstance(matches[0][2], dict):
                raise StoopwatchError("model_metadata", "Model metadata is missing or ambiguous; configure catalog IDs or explicit capacities")
            _, selected_provider, record = matches[0]
        limits = record.get("limit") if isinstance(record.get("limit"), dict) else {}
        context = profile.context_window or limits.get("context")
        output = profile.output_limit or limits.get("output")
        if any(type(value) is not int or value <= 0 for value in (context, output)) or output > context:
            raise StoopwatchError("model_metadata", "The model requires valid context and output capacities")
        if record.get("tool_call") is False:
            raise StoopwatchError("model_metadata", "The selected model does not support tool calling")
        if profile.max_output_tokens is not None and profile.max_output_tokens > output:
            raise StoopwatchError("configuration", "Configured output tokens exceed the detected model capacity")
        facts = {"model": profile.model, "provider": profile.provider, "catalog_provider": selected_provider,
                 "catalog_model": model_id, "context_window": context, "output_limit": output,
                 "max_output_tokens": profile.max_output_tokens or output, "tool_call": record.get("tool_call"),
                 "reasoning": record.get("reasoning"), "source": self.source if use_catalog else "operator"}
        facts["digest"] = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
        return facts

    async def load(self, *, refresh=False) -> dict[str, Any]:
        if self._catalog is not None and not refresh:
            return self._catalog
        try:
            if self.path:
                value = json.loads(self.path.read_text())
            else:
                client = self.client or httpx.AsyncClient(timeout=30, follow_redirects=False, trust_env=False)
                try:
                    response = await client.get(self.url)
                    response.raise_for_status()
                    value = response.json()
                finally:
                    if self.client is None:
                        await client.aclose()
            if not isinstance(value, dict):
                raise ValueError("Invalid catalog")
            self._catalog = value
            return value
        except (OSError, ValueError, httpx.HTTPError) as exc:
            raise StoopwatchError("model_metadata", "Model catalog unavailable; supply offline metadata or explicit capacities") from exc
