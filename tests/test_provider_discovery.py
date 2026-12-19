"""The installed SDK owns provider membership; discovery never connects to a model."""
import builtins
from dataclasses import FrozenInstanceError

import pytest

from stoopwatch.domain import StoopwatchError
from stoopwatch.provider_discovery import _from_schema, discover_providers


@pytest.fixture(autouse=True)
def clear_discovery_cache():
    discover_providers.cache_clear()
    yield
    discover_providers.cache_clear()


def test_installed_sdk_groups_class_names_native_aliases_and_gateway_routes():
    inventory = {provider.class_key: provider for provider in discover_providers()}
    assert {"openai", "openai-chat", "openai-responses", "openai-decisions", "OpenAI"} <= set(inventory["OpenAI"].names)
    assert "google-cloud" in inventory["GoogleCloud"].names
    assert "openrouter" in inventory["OpenRouter"].names
    assert "gateway/openai" in inventory["Gateway"].names
    assert "gateway/converse" in inventory["Gateway"].names
    assert inventory["OpenAICodex"].names == ("OpenAICodex", "openai-codex")
    assert {"api_key", "base_url"} <= set(inventory["OpenAI"].argument_names)
    with pytest.raises(FrozenInstanceError):
        inventory["OpenAI"].class_key = "changed"


def test_discovery_ignores_model_catalogs_and_does_not_resolve_credentials_or_create_providers(monkeypatch):
    import socket

    from pydantic_ai import models, providers

    def forbidden(*args, **kwargs):
        raise AssertionError("Discovery must not consult models, credentials, provider instances or the network")

    monkeypatch.setattr(models, "known_model_names", forbidden)
    monkeypatch.setattr(providers, "infer_provider", forbidden)
    monkeypatch.setattr(providers.Provider, "credential_from_env", classmethod(forbidden))
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    assert any("openrouter" in entry.names for entry in discover_providers())


def test_runtime_inventory_is_cached(monkeypatch):
    from pydantic_ai.agent import AgentSpec
    original = AgentSpec.model_json_schema_with_capabilities
    calls = []

    def schema(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(AgentSpec, "model_json_schema_with_capabilities", schema)
    first = discover_providers()
    assert discover_providers() is first
    assert calls == [True]


def test_missing_optional_agent_package_is_an_empty_inventory(monkeypatch):
    original = builtins.__import__

    def without_agent(name, *args, **kwargs):
        if name == "pydantic_ai.agent":
            raise ModuleNotFoundError("No module named pydantic_ai", name="pydantic_ai")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_agent)
    assert discover_providers() == ()


def test_broken_transitive_sdk_dependency_is_not_mistaken_for_an_uninstalled_agent(monkeypatch):
    original = builtins.__import__

    def broken_dependency(name, *args, **kwargs):
        if name == "pydantic_ai.agent":
            raise ModuleNotFoundError("fixture missing dependency", name="some_sdk_dependency")
        return original(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", broken_dependency)
    with pytest.raises(StoopwatchError) as failure:
        discover_providers()
    assert failure.value.kind == "configuration"
    assert "some_sdk_dependency" not in str(failure.value)


def schema_fixture(entries, definitions=None):
    return {"$defs": {"ModelSpec": {"properties": {"provider": {"anyOf": entries}}}, **(definitions or {})}}


def test_new_adapter_membership_comes_from_schema_without_a_local_provider_list():
    fields = {"type": "object", "properties": {"api_key": {"type": "string"}, "base_url": {"type": "string"}}}
    entries = [{"type": "object", "properties": {name: {"$ref": "#/$defs/SomeArguments"}}, "required": [name]}
               for name in ["FutureVendor", "future-vendor", "future-responses"]]
    rows = _from_schema(schema_fixture(entries, {"SomeArguments": fields}))
    assert len(rows) == 1
    assert rows[0].class_key == "FutureVendor"
    assert rows[0].names == ("FutureVendor", "future-responses", "future-vendor")
    assert rows[0].argument_names == ("api_key", "base_url")


@pytest.mark.parametrize("schema", [
    {},
    schema_fixture([]),
    schema_fixture([{"type": "number"}]),
    schema_fixture([{"type": "string", "const": "unmatched-alias"}]),
    schema_fixture([{"type": "object", "properties": {"Fixture": {"$ref": "https://untrusted/schema"}}, "required": ["Fixture"]}]),
    schema_fixture([{"$ref": "#/$defs/Loop"}], {"Loop": {"$ref": "#/$defs/Loop"}}),
])
def test_unknown_schema_shapes_fail_clearly_without_following_external_references(schema):
    with pytest.raises(StoopwatchError) as failure:
        _from_schema(schema)
    assert failure.value.kind == "configuration"


def test_an_alias_cannot_silently_select_two_different_adapter_schemas():
    entries = [{"type": "object", "properties": {name: {"$ref": f"#/$defs/{adapter}"}}, "required": [name]}
               for name, adapter in [("First", "FirstArgs"), ("shared", "FirstArgs"),
                                     ("Second", "SecondArgs"), ("shared", "SecondArgs")]]
    fields = {"type": "object", "properties": {}}
    with pytest.raises(StoopwatchError):
        _from_schema(schema_fixture(entries, {"FirstArgs": fields, "SecondArgs": fields}))
