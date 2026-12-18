"""Adapt verified skill locations to official capabilities and Hunch evidence IDs."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Any

from pydantic_ai.capabilities import Hooks
from pydantic_ai.exceptions import ModelRetry, ToolFailed, ToolRetriesExceeded, ToolRetryError
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolReturnPart
from pydantic_ai.workspaces import AuthorityWorkspace, LocalWorkspaceBackend, ReadOnlyWorkspace, Workspace
from pydantic_ai_harness import Skills


class SkillRuntime:
    """Keep repository identities separate; upstream owns parsing and skill tools."""

    def __init__(self, rows: list[dict]):
        self.directories = {(row.get("namespace", "project"), row["name"]): Path(row["path"])
                            for row in rows if row.get("status", "ready") == "ready" and "path" in row}
        self.tools: dict[str, tuple[str, str]] = {}
        self.capabilities = []
        groups: dict[str, list[tuple[str, Path]]] = defaultdict(list)
        for (namespace, name), directory in self.directories.items():
            groups[namespace].append((name, directory))
        for namespace, entries in sorted(groups.items()):
            libraries = list(dict.fromkeys(directory.parent for _, directory in entries))
            workspace = ReadOnlyWorkspace(AuthorityWorkspace(
                Workspace(LocalWorkspaceBackend(libraries[0])), authority="none"))
            capability = Skills(libraries, include=[name for name, _ in entries],
                                unknown_names="skip", workspace=workspace, read_files=True)
            # Public capability identity and PrefixTools retain each repository's
            # own catalog, including different versions with the same skill name.
            capability.id = f"skills_{namespace}"
            self.capabilities.append(capability.prefix_tools(namespace))
            for tool in ("list_skills", "load_skill", "read_skill_file"):
                self.tools[f"{namespace}_{tool}"] = (namespace, tool)

        if self.tools:
            hooks = Hooks(id="skill_read_failures")

            @hooks.on.tool_execute(tools=list(self.tools))
            async def terminal_read_failure(_ctx, *, args, handler, **_):
                try:
                    return await handler(args)
                except (ModelRetry, ToolRetryError) as error:
                    # A refused read is an observation: let the model adapt
                    # without scheduling another call or spending retries.
                    raise ToolFailed(str(error)) from None
                except ToolRetriesExceeded as error:
                    # With a zero retry budget the SDK wraps ModelRetry before
                    # outer execution hooks run. Recover only that read refusal;
                    # unrelated library or validation failures still propagate.
                    if isinstance(error.__cause__, ModelRetry):
                        raise ToolFailed(str(error.__cause__)) from None
                    raise

            self.capabilities.append(hooks)

    def source(self, source_id: str) -> tuple[Path, str]:
        """Resolve a generic source-tool path into an already verified skill tree."""
        namespace, name, path = source_id.removeprefix("skill:").split("/", 2)
        return self.directories[namespace, name], path

    def collect(self, messages: list[Any], sources: dict[str, dict]) -> None:
        """Record successful official skill reads, never model-declared citations."""
        calls = {}
        for message in messages:
            if isinstance(message, ModelResponse):
                calls.update({call.tool_call_id: call for call in message.tool_calls})
            elif isinstance(message, ModelRequest):
                for part in message.parts:
                    if not isinstance(part, ToolReturnPart) or part.outcome != "success":
                        continue
                    call = calls.get(part.tool_call_id)
                    identity = self.tools.get(part.tool_name)
                    if (call is None or call.tool_name != part.tool_name
                            or identity is None or identity[1] == "list_skills"):
                        continue
                    namespace, tool = identity
                    args = call.args_as_dict()
                    name = args["name"] if tool == "load_skill" else args["skill"]
                    path = "SKILL.md" if tool == "load_skill" else args["path"]
                    directory = self.directories.get((namespace, name))
                    if directory is None:
                        continue
                    target = (directory / path).resolve()
                    if not target.is_relative_to(directory.resolve()):
                        continue  # The upstream tool already refuses these paths.
                    source_id = f"skill:{namespace}/{name}/{path}"
                    if source_id not in sources:
                        with target.open("rb") as source:
                            digest = hashlib.file_digest(source, "sha256").hexdigest()
                        sources[source_id] = {"kind": "skill", "sha256": digest}
