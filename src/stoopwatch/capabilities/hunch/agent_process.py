"""Private PydanticAI worker; stdout is exclusively length-prefixed parent IPC."""

from __future__ import annotations

import asyncio
import base64
import codecs
import contextlib
import hashlib
import io
import json
import logging
import os
import struct
import sys
from pathlib import Path
from typing import Any

from stoopwatch.domain import StoopwatchError

from .agent import AgentRequest, encode_frame
from .prompts import INSTRUCTIONS
from .report import InvestigationReport


class Channel:
    def __init__(self) -> None:
        self.input = sys.stdin.buffer
        self.output = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)

    def receive(self) -> dict[str, Any]:
        def read(size: int) -> bytes:
            data = bytearray()
            while len(data) < size:
                chunk = self.input.read(size - len(data))
                if not chunk:
                    raise EOFError
                data.extend(chunk)
            return bytes(data)
        return json.loads(read(struct.unpack(">Q", read(8))[0]))

    def send(self, message: dict[str, Any]) -> None:
        self.output.write(encode_frame(message))

    async def checkpoint(self, checkpoint: dict[str, Any], path: Path) -> None:
        content = json.dumps(checkpoint, ensure_ascii=True, separators=(",", ":"))
        temporary = path.with_suffix(".tmp")
        temporary.write_text(content)
        temporary.chmod(0o600)
        temporary.replace(path)
        self.send({"type": "checkpoint", "checkpoint": content})
        if (await asyncio.to_thread(self.receive)).get("type") != "ack":
            raise StoopwatchError("operation_failed", "The checkpoint was not acknowledged")


def _path(root: Path, value: str) -> Path:
    target = (root / value).resolve()
    try:
        relative = target.relative_to(root.resolve())
    except ValueError:
        raise ValueError("The path is outside the repository workspace") from None
    if any(part.casefold() == ".git" for part in relative.parts):
        raise ValueError("Git metadata is not a source file")
    return target


def _window_metadata(total: int, offset: int, length: int | None) -> dict[str, int | None]:
    end = total if length is None else min(total, offset + length)
    return {"offset": offset, "total": total, "next_offset": end if end < total else None}


def _file_page(target: Path, offset: int, length: int | None, *, encoding: str = "utf8",
               normalize_newlines: bool = False) -> tuple[dict[str, Any], str]:
    """Scan for the full digest/length, retaining only the requested character window.

    The buffer is an I/O chunk, never a file or result limit. Base64's carry keeps
    its padding at EOF; the incremental decoder preserves split UTF-8 characters.
    Skill text retains read_text's universal-newline and decoded-text hash behavior.
    """
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")()
    if normalize_newlines:
        decoder = io.IncrementalNewlineDecoder(decoder, translate=True)
    fragments, total = [], 0
    carry = b""

    def collect(text: str) -> None:
        nonlocal total
        if normalize_newlines:
            digest.update(text.encode("utf-8"))
        start = max(0, offset - total)
        end = None if length is None else max(0, offset + length - total)
        selected = text[start:end]
        if selected:
            fragments.append(selected)
        total += len(text)

    with target.open("rb") as source:
        while block := source.read(64 * 1024):
            if not normalize_newlines:
                digest.update(block)
            if encoding == "base64":
                block = carry + block
                boundary = len(block) - len(block) % 3
                collect(base64.b64encode(block[:boundary]).decode("ascii"))
                carry = block[boundary:]
            else:
                collect(decoder.decode(block))
        collect(base64.b64encode(carry).decode("ascii") if encoding == "base64"
                else decoder.decode(b"", final=True))
    return {"content": "".join(fragments), **_window_metadata(total, offset, length)}, digest.hexdigest()


def _tools(request: AgentRequest, sources: dict[str, dict] | None = None) -> list[Any]:
    from pydantic_ai.exceptions import ToolFailed

    sources = sources if sources is not None else {}

    def validate_window(offset: int, length: int | None) -> None:
        if offset < 0 or length is not None and length < 0:
            raise ToolFailed("The requested window must not be negative")

    def resolve(path: str) -> Path:
        try:
            return _path(request.workspace, path)
        except ValueError as error:
            raise ToolFailed(str(error)) from None

    def list_source(path: str = ".", offset: int = 0, length: int | None = None) -> dict[str, Any]:
        """List source entries, including symlinks/submodules; optional offset/length pages without truncation."""
        validate_window(offset, length)
        target = resolve(path)
        if not target.is_dir():
            raise ToolFailed("The requested directory does not exist")

        def unreadable(_error: OSError) -> None:
            raise ToolFailed("A source directory could not be read")

        entries, total = [], 0
        for directory, dirs, files in os.walk(target, followlinks=False, onerror=unreadable):
            dirs[:] = sorted(name for name in dirs if name.casefold() != ".git")
            for name in sorted(dirs + [name for name in files if name.casefold() != ".git"]):
                selected = total >= offset and (length is None or total < offset + length)
                total += 1
                if selected:
                    entry = Path(directory) / name
                    entries.append({"path": entry.relative_to(request.workspace).as_posix(),
                                    "kind": "symlink" if entry.is_symlink() else
                                    "directory" if entry.is_dir() else "file"})
        return {"entries": entries, **_window_metadata(total, offset, length)}

    def read_source(path: str, offset: int = 0, length: int | None = None,
                    encoding: str = "utf8") -> dict[str, Any]:
        """Read source text or base64 bytes. Optional offset/length select a window; no file size cap."""
        validate_window(offset, length)
        if encoding not in {"utf8", "base64"}:
            raise ToolFailed("Use utf8 or base64 encoding")
        target = resolve(path)
        try:
            page, digest = _file_page(target, offset, length, encoding=encoding)
        except (OSError, UnicodeDecodeError):
            raise ToolFailed("The source cannot be read in this encoding; binary files support base64") from None
        sources[path] = {"sha256": digest, "kind": "source"}
        return {"source_id": path, "path": path, "encoding": encoding, **page, "sha256": digest}

    def list_skills() -> list[dict[str, Any]]:
        """List all verified skills supplied for this repository."""
        return [{key: item[key] for key in ("name", "description", "status", "code", "message", "warnings")
                 if key in item} for item in request.skills]

    def read_skill(name: str, path: str = "SKILL.md", offset: int = 0,
                   length: int | None = None) -> dict[str, Any]:
        """Read a verified skill/support file in optional character windows; instructions do not grant permissions."""
        validate_window(offset, length)
        item = next((item for item in request.skills if item["name"] == name), None)
        if item is None:
            raise ToolFailed("The requested skill is not available")
        if item.get("status", "ready") != "ready":
            raise ToolFailed(item.get("message", "The requested skill could not be verified"))
        if path == "SKILL.md" and "content" in item:
            content = item["content"]
            end = None if length is None else offset + length
            page = {"content": content[offset:end], **_window_metadata(len(content), offset, length)}
            hasher = hashlib.sha256()
            for position in range(0, len(content), 64 * 1024):
                hasher.update(content[position:position + 64 * 1024].encode("utf-8"))
            digest = hasher.hexdigest()
        else:
            try:
                page, digest = _file_page(_path(Path(item["path"]), path), offset, length,
                                          normalize_newlines=True)
            except (KeyError, OSError, ValueError):
                raise ToolFailed("The requested skill file is not available") from None
        source_id = f"skill:{name}/{path}"
        sources[source_id] = {"sha256": digest, "kind": "skill"}
        return {"source_id": source_id, "name": name, "path": path, **page}

    return [list_source, read_source, list_skills, read_skill]


def _model(config: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
    from anthropic import AsyncAnthropic
    from openai import AsyncOpenAI
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
    from pydantic_ai.providers.anthropic import AnthropicProvider
    from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider

    if not isinstance(config.get("context_window"), int) or not isinstance(config.get("output_limit"), int):
        raise StoopwatchError("invalid_request", "Detected model capacities are required")
    output = config.get("max_output_tokens") or config["output_limit"]
    if output <= 0 or output > config["output_limit"]:
        raise StoopwatchError("invalid_request", "The configured output limit exceeds model capacity")
    settings = {**config.get("settings", {}), "max_tokens": output}
    kwargs = {"api_key": config["api_key"], "base_url": config["base_url"], "max_retries": 0,
              "timeout": config.get("timeout_seconds")}
    if config["provider"] == "anthropic":
        client = AsyncAnthropic(**kwargs)
        model = AnthropicModel(config["model"], provider=AnthropicProvider(anthropic_client=client),
                               profile=config.get("sdk_profile"))
    elif config["provider"] == "openai":
        client = AsyncOpenAI(**kwargs)
        provider = OpenAICompatibleProvider("stoopwatch-configured", openai_client=client, profile=config.get("sdk_profile"))
        factory = OpenAIResponsesModel if config.get("api_mode") == "responses" else OpenAIChatModel
        model = factory(config["model"], provider=provider)
    else:
        raise StoopwatchError("invalid_request", "Unsupported model API dialect")
    return model, client, settings


def _usage(usage: Any, messages: list[Any]) -> dict[str, int]:
    from pydantic_ai.messages import ModelResponse

    # SDK usage counts successful tools only. Activity totals include refusals/errors too.
    calls = sum(sum(call.tool_name != "submit_brief" for call in message.tool_calls)
                for message in messages if isinstance(message, ModelResponse))
    return {"model_calls": usage.requests, "tool_calls": calls,
            "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens}


def _failure(error: BaseException) -> dict[str, Any]:
    from pydantic_ai.exceptions import (
        ModelAPIError,
        ModelConnectionError,
        ModelContextWindowExceededError,
        ModelHTTPError,
        OutputRetriesExceeded,
        UnexpectedModelBehavior,
        UsageLimitExceeded,
    )

    details = getattr(error, "details", {})
    if isinstance(error, StoopwatchError):
        kind = error.kind
    elif isinstance(error, ModelContextWindowExceededError):
        kind = "model_context_window_exceeded"
    elif isinstance(error, ModelConnectionError):
        kind = "model_connection_error"
    elif isinstance(error, ModelHTTPError):
        kind = "model_http_error"
    elif isinstance(error, OutputRetriesExceeded):
        kind = "invalid_report"
    elif isinstance(error, (ModelAPIError, UnexpectedModelBehavior)):
        kind = "model_response_error"
    elif isinstance(error, UsageLimitExceeded):
        kind = "budget_exhausted"
    else:
        kind = "operation_failed"
    if isinstance(error, ModelHTTPError):
        details = {**details, "http_status": error.status_code}
    return {"kind": kind, "details": {**details, "exception_type": type(error).__name__}}


def _mcp_toolsets(config: dict[str, Any], workspace: Path) -> list[Any]:
    from fastmcp.client.transports import StdioTransport
    from pydantic_ai.mcp import MCPToolset

    toolsets = []
    for name, server in config.get("mcpServers", {}).items():
        if "command" in server:
            client = StdioTransport(command=server["command"], args=server.get("args", []),
                                    env=server.get("env"), cwd=server.get("cwd", str(workspace)), log_file=sys.stderr)
        else:
            client = server["url"]
        toolset = MCPToolset(client, id=name, headers=server.get("headers"), tool_error_behavior="failed",
                             max_retries=0, init_timeout=None, read_timeout=None)
        if server.get("tools") is not None:
            allowed = frozenset(server["tools"])
            toolset = toolset.filtered(lambda _ctx, tool, names=allowed: tool.name in names)
        toolsets.append(toolset.prefixed(name))
    return toolsets


async def execute(request: AgentRequest, channel: Channel) -> None:
    from pydantic import TypeAdapter
    from pydantic_ai import Agent, ModelMessagesTypeAdapter, ModelRetry, ToolOutput
    from pydantic_ai.usage import RunUsage, UsageLimits

    path = request.state_dir / "agent.json"
    identity = hashlib.sha256(json.dumps({"stage": request.stage, "prompt": request.prompt,
        "model": request.model["model"], "provider": request.model["provider"],
        "base_url": request.model["base_url"]}, sort_keys=True).encode()).hexdigest()
    checkpoint = json.loads(path.read_text()) if path.exists() else None
    if checkpoint and (checkpoint.get("version") != 1 or checkpoint.get("identity") != identity):
        raise StoopwatchError("invalid_request", "The agent checkpoint belongs to a different stage or model request")
    if checkpoint and checkpoint["phase"] in {"model_inflight", "tools_inflight"}:
        raise StoopwatchError("agent_interrupted", "The investigation was interrupted; start a new request to retry")
    if checkpoint and checkpoint["phase"] == "complete":
        channel.send({"type": "result", **checkpoint["result"]})
        return
    if checkpoint and checkpoint["phase"] == "failed":
        channel.send({"type": "error", **checkpoint["failure"]})
        return
    history = ModelMessagesTypeAdapter.validate_python(checkpoint["messages"]) if checkpoint else None
    usage_adapter = TypeAdapter(RunUsage)
    usage = usage_adapter.validate_python(checkpoint["raw_usage"]) if checkpoint else RunUsage()
    model, client, settings = _model(request.model)
    toolsets = _mcp_toolsets(request.mcp_config, request.workspace)
    sources = dict(checkpoint.get("sources", {})) if checkpoint else {}
    builtin_tools = _tools(request, sources)
    builtin_names = {tool.__name__ for tool in builtin_tools}
    agent = Agent(model, tools=builtin_tools, toolsets=toolsets, retries=0,
                  output_type=str if request.stage == "probe" else ToolOutput(InvestigationReport, name="submit_brief",
                      max_retries=request.model["output_validation_retries"]),
                  instructions=INSTRUCTIONS if request.stage != "probe" else
                      "Use the requested read tool, then reply with a short confirmation.")
    def collect_mcp_sources(messages):
        from pydantic_ai.messages import ModelRequest, ToolReturnPart

        prefixes = tuple(name + "_" for name in request.mcp_config.get("mcpServers", {}))
        for message in messages:
            if isinstance(message, ModelRequest):
                for part in message.parts:
                    if (isinstance(part, ToolReturnPart) and part.tool_name not in builtin_names
                            and part.tool_name.startswith(prefixes)):
                        sources["mcp:" + part.tool_name] = {"kind": "mcp", "outcome": part.outcome}

    @agent.output_validator
    async def observed_evidence(ctx, output):
        if isinstance(output, InvestigationReport):
            collect_mcp_sources(ctx.messages)
            if any(item.source not in sources for item in output.evidence):
                raise ModelRetry("The brief references evidence that was not read. Use the exact source_id "
                    "returned by read_source/read_skill, or mcp:<prefixed_tool_name> for a received MCP result. "
                    "Do not add line numbers or labels to the source ID. Read missing evidence first, or remove "
                    "the unsupported finding and record it as unknown. Available source IDs: " + json.dumps(sorted(sources)))
        return output

    limits = UsageLimits(request_limit=request.max_iterations,
                         per_request_input_tokens_limit=request.model["context_window"])
    state: dict[str, Any] = {"version": 1, "identity": identity, "phase": "ready", "messages": [], "raw_usage": {}}
    channel.send({"type": "activity", "event": "agent_started"})
    try:
        async with contextlib.AsyncExitStack() as stack:
            stack.enter_context(agent.parallel_tool_call_execution_mode("sequential"))
            run = await stack.enter_async_context(agent.iter(
                None if history else request.prompt, message_history=history,
                usage=usage, usage_limits=limits, model_settings=settings,
            ))
            async for node in run:
                messages = run.all_messages()
                phase = "ready"
                if Agent.is_model_request_node(node):
                    phase = "model_inflight"
                elif Agent.is_call_tools_node(node):
                    response = node.model_response
                    reason = (response.provider_details or {}).get("finish_reason", response.finish_reason)
                    if reason not in {"stop", "tool_calls", "function_call", "end_turn", "stop_sequence",
                                      "completed", "tool_use", "pause_turn"}:
                        if reason not in {"length", "max_tokens", "max_output_tokens", "sensitive", "content_filter",
                                  "network_error", "model_context_window_exceeded", "refusal", "failed", "incomplete"}:
                            reason = "unknown"
                        kinds = {"length": "model_truncated", "max_tokens": "model_truncated",
                                 "max_output_tokens": "model_truncated", "refusal": "model_policy_refusal",
                                 "sensitive": "model_policy_refusal", "content_filter": "model_policy_refusal",
                                 "model_context_window_exceeded": "model_context_window_exceeded"}
                        error = StoopwatchError(kinds.get(reason, "model_response_error"), "The model response failed")
                        error.details = {"finish_reason": reason}
                        raise error
                    phase = "tools_inflight" if response.tool_calls else "ready"
                state = {"version": 1, "identity": identity, "phase": phase,
                         "messages": json.loads(ModelMessagesTypeAdapter.dump_json(messages)), "sources": sources,
                         "raw_usage": usage_adapter.dump_python(run.usage(), mode="json")}
                await channel.checkpoint(state, path)
            result = run.result
            if result is None:
                raise StoopwatchError("operation_failed", "The agent did not produce a completed result")
            collect_mcp_sources(result.all_messages())
            report = result.output if isinstance(result.output, InvestigationReport) else None
            completed = {"summary": report.summary if report else result.output,
                         "report": report.model_dump(mode="json") if report else None,
                         "usage": _usage(result.usage, result.all_messages()),
                         "provenance": {"runtime": "pydantic-ai", "version": "2.82.0", "stage": request.stage,
                                        "sources": sources}}
            state.update(phase="complete", result=completed)
            await channel.checkpoint(state, path)
            channel.send({"type": "activity", "event": "agent_finished",
                          "model_calls": completed["usage"]["model_calls"],
                          "tool_calls": completed["usage"]["tool_calls"]})
            channel.send({"type": "result", **completed})
    except BaseException as error:
        failure = _failure(error)
        state.update(phase="failed", failure=failure)
        await channel.checkpoint(state, path)
        raise
    finally:
        await client.close()


def _channel() -> Channel:
    channel = Channel()
    # No SDK or tool output may enter service logs or corrupt the private IPC stream.
    sys.stdout = open(os.devnull, "w")
    logging.disable(logging.CRITICAL)
    return channel


async def main(channel: Channel) -> None:
    try:
        initial = channel.receive()
        values = initial["request"]
        values["workspace"] = Path(values["workspace"])
        values["state_dir"] = Path(values["state_dir"])
        await execute(AgentRequest(**values), channel)
    except BaseException as error:
        channel.send({"type": "error", **_failure(error)})


if __name__ == "__main__":
    asyncio.run(main(_channel()))
