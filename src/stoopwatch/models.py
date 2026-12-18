"""Resolve provider-specific model facts without guessed context/output capacities."""

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import ModelProfile
from .domain import StoopwatchError


class ModelCatalog:
    def __init__(self, url: str, path: Path | None = None, client: httpx.AsyncClient | None = None):
        self.url, self.path, self.client = url, path, client
        self._catalog: dict[str, Any] | None = None

    async def resolve(self, profile: ModelProfile) -> dict[str, Any]:
        record: dict[str, Any] = {}
        selected_provider = profile.catalog_provider
        model_id = profile.catalog_model or profile.model
        complete = profile.context_window is not None and profile.output_limit is not None
        if not complete:
            catalog = await self.load()
            matches = []
            target = urlsplit(profile.base_url)
            for provider, entry in catalog.items():
                if not isinstance(entry, dict) or model_id not in entry.get("models", {}):
                    continue
                if selected_provider is not None and provider != selected_provider:
                    continue
                origin = urlsplit(entry.get("api", ""))
                path = origin.path.rstrip("/")
                score = len(path) + 1 if (origin.scheme, origin.netloc) == (target.scheme, target.netloc) and (
                    target.path == path or target.path.startswith(path + "/")
                ) else 0
                matches.append((score, provider, entry["models"][model_id]))
            if matches and selected_provider is None and max(item[0] for item in matches) > 0:
                best = max(item[0] for item in matches)
                matches = [item for item in matches if item[0] == best]
            if len(matches) != 1:
                raise StoopwatchError("model_metadata", "Model metadata is missing or ambiguous; configure catalog IDs or explicit capacities")
            _, selected_provider, record = matches[0]
        limits = record.get("limit", {})
        context = profile.context_window or limits.get("context")
        output = profile.output_limit or limits.get("output")
        if any(type(value) is not int or value <= 0 for value in (context, output)) or output > context:
            raise StoopwatchError("model_metadata", "The model requires valid context and output capacities")
        if record.get("tool_call") is False:
            raise StoopwatchError("model_metadata", "The selected model does not support tool calling")
        if profile.max_output_tokens is not None and profile.max_output_tokens > output:
            raise StoopwatchError("configuration", "Configured output tokens exceed the detected model capacity")
        facts = {"model": profile.model, "provider": profile.provider, "catalog_provider": selected_provider,
                 "context_window": context, "output_limit": output,
                 "max_output_tokens": profile.max_output_tokens or output,
                 "source": "operator" if complete else "catalog-file" if self.path else self.url}
        facts["digest"] = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
        return facts

    async def load(self) -> dict[str, Any]:
        if self._catalog is not None:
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
