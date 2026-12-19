"""Discover spec-configurable provider adapters through PydanticAI's public schema.

This inventory contains no client instances or credentials. Stoopwatch's provider
configuration supplies UI labels, supported authentication flows and runtime policy.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from typing import Any

from .domain import StoopwatchError


@dataclass(frozen=True)
class DiscoveredProvider:
    class_key: str
    names: tuple[str, ...]
    argument_names: tuple[str, ...]


def _schema_error() -> StoopwatchError:
    return StoopwatchError("configuration", "The installed PydanticAI provider schema could not be read")


def _resolve(schema: dict, value: Any) -> dict:
    visited: set[str] = set()
    while isinstance(value, dict) and "$ref" in value:
        reference = value["$ref"]
        if not isinstance(reference, str) or not reference.startswith("#/") or reference in visited:
            raise _schema_error()
        visited.add(reference)
        resolved: Any = schema
        for part in reference[2:].split("/"):
            if not isinstance(resolved, dict):
                raise _schema_error()
            resolved = resolved.get(part.replace("~1", "/").replace("~0", "~"))
        if not isinstance(resolved, dict):
            raise _schema_error()
        value = {**resolved, **{key: item for key, item in value.items() if key != "$ref"}}
    if not isinstance(value, dict):
        raise _schema_error()
    return value


def _from_schema(schema: dict[str, Any]) -> tuple[DiscoveredProvider, ...]:
    """Read provider alternatives, grouping constructor aliases by their argument reference."""
    try:
        provider_union = schema["$defs"]["ModelSpec"]["properties"]["provider"]
        alternatives = _resolve(schema, provider_union)["anyOf"]
        if not isinstance(alternatives, list) or not alternatives:
            raise _schema_error()
        groups: dict[str, set[str]] = {}
        arguments: dict[str, tuple[str, ...]] = {}
        strings: set[str] = set()
        configured_names: dict[str, str] = {}
        for alternative in alternatives:
            entry = _resolve(schema, alternative)
            if entry.get("type") == "string":
                values = entry.get("enum", [entry.get("const")])
                if not isinstance(values, list) or not values or any(not isinstance(name, str) or not name for name in values):
                    raise _schema_error()
                strings.update(values)
                continue
            properties = entry.get("properties")
            if entry.get("type") != "object" or not isinstance(properties, dict) or len(properties) != 1:
                raise _schema_error()
            name, argument_ref = next(iter(properties.items()))
            if not isinstance(name, str) or not name or name not in entry.get("required", []):
                raise _schema_error()
            if not isinstance(argument_ref, dict) or not isinstance(argument_ref.get("$ref"), str):
                raise _schema_error()
            argument_schema = _resolve(schema, argument_ref)
            fields = argument_schema.get("properties", {})
            if argument_schema.get("type") != "object" or not isinstance(fields, dict) or any(not isinstance(key, str) for key in fields):
                raise _schema_error()
            reference = argument_ref["$ref"]
            if name in configured_names and configured_names[name] != reference:
                raise _schema_error()
            groups.setdefault(reference, set()).add(name)
            arguments[reference] = tuple(sorted(fields))
            configured_names[name] = reference

        # Providers with no configurable arguments have only string alternatives.
        # Their class-style and kebab-case names can be paired exactly without
        # importing a provider class; ambiguous or unmatched shapes fail explicitly.
        for name in strings - configured_names.keys():
            normalized = name.replace("-", "").replace("_", "").casefold()
            key = f"constant:{normalized}"
            groups.setdefault(key, set()).add(name)
            arguments[key] = ()

        discovered = []
        for reference, names in groups.items():
            class_names = [name for name in names if name[0].isupper()]
            if len(class_names) == 1:
                class_key = class_names[0]
            elif not class_names and all(name.startswith("gateway/") for name in names):
                class_key = "Gateway"
            else:
                raise _schema_error()
            ordered = tuple(sorted(names, key=lambda name: (name != class_key, name)))
            discovered.append(DiscoveredProvider(class_key, ordered, arguments[reference]))
        if len({item.class_key for item in discovered}) != len(discovered):
            raise _schema_error()
        return tuple(sorted(discovered, key=lambda item: item.class_key.casefold()))
    except (KeyError, TypeError, AttributeError, IndexError) as error:
        raise _schema_error() from error


@cache
def discover_providers() -> tuple[DiscoveredProvider, ...]:
    """List SDK spec adapters without constructing clients or resolving credentials.

    The SDK excludes adapters whose optional packages are missing. Gateway routes
    are a special case: callers must also check their upstream adapter is installed.
    Providers opting out of agent specs are outside this discovery interface.

    The agent extra is optional: its absence yields an empty inventory. An SDK
    import failure or unsupported schema is a configuration error, never a silent
    fallback to a stale list. Installing/upgrading dependencies requires a restart.
    """
    try:
        from pydantic_ai.agent import AgentSpec
    except ModuleNotFoundError as error:
        if error.name == "pydantic_ai":
            return ()
        raise _schema_error() from error
    except ImportError as error:
        raise _schema_error() from error
    try:
        return _from_schema(AgentSpec.model_json_schema_with_capabilities())
    except StoopwatchError:
        raise
    except Exception as error:
        raise _schema_error() from error
