"""Hunch runtime, isolated as a local child process inside the Stoopwatch pod.

The pipe is a private protocol. Only allowlisted activity fields reach application logs.
The parent acknowledges each checkpoint before the child takes its next agent step.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import struct
import sys
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from stoopwatch.domain import StoopwatchError

from .report import InvestigationReport


@dataclass(frozen=True)
class AgentRequest:
    stage: str
    prompt: str
    workspace: Path
    state_dir: Path
    model: dict[str, Any]
    mcp_config: dict[str, Any] = field(default_factory=dict)
    skills: list[dict[str, Any]] = field(default_factory=list)
    max_iterations: int | None = None
    timeout_seconds: float | None = None
    sentry_evidence: bool = False


@dataclass(frozen=True)
class AgentResult:
    summary: str
    usage: dict[str, int]
    provenance: dict[str, Any]
    report: InvestigationReport | None = None


Checkpoint = Callable[[bytes], Awaitable[None]]
Activity = Callable[[dict[str, Any]], Awaitable[None]]
EvidenceReader = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def encode_frame(value: dict[str, Any]) -> bytes:
    payload = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()
    return struct.pack(">Q", len(payload)) + payload


async def read_frame(reader: asyncio.StreamReader) -> dict[str, Any]:
    size = struct.unpack(">Q", await reader.readexactly(8))[0]
    value = json.loads(await reader.readexactly(size))
    if not isinstance(value, dict):
        raise StoopwatchError("internal_error", "The agent returned an invalid protocol message")
    return value


def _environment() -> dict[str, str]:
    # The SDK gets its one selected credential over the private request pipe.
    # MCP children inherit neither service credentials nor unrelated SDK keys.
    allowed = ("PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "SYSTEMROOT")
    env = {name: os.environ[name] for name in allowed if name in os.environ}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[3])
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _prepare(request: AgentRequest) -> dict[str, str]:
    workspace, state = request.workspace.resolve(), request.state_dir.resolve()
    if state.is_relative_to(workspace) or workspace.is_relative_to(state):
        raise StoopwatchError("invalid_request", "Agent state and source workspace must be separate directories")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    return _environment()


async def _stop(process: asyncio.subprocess.Process) -> None:
    # Descendants normally share this session; stopping the leader alone leaves MCP children alive.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), 5)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
    # An MCP child can outlive a parent which has already exited.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


class AgentRunner:
    async def run(
        self, request: AgentRequest, on_checkpoint: Checkpoint | None = None,
        on_activity: Activity | None = None,
        on_evidence: EvidenceReader | None = None,
    ) -> AgentResult:
        if request.max_iterations is not None and request.max_iterations <= 0:
            raise StoopwatchError("invalid_request", "The configured model request limit must be positive")
        if request.timeout_seconds is not None and request.timeout_seconds <= 0:
            raise StoopwatchError("invalid_request", "The configured agent timeout must be positive")
        env = await asyncio.to_thread(_prepare, request)
        home = await asyncio.to_thread(tempfile.mkdtemp, prefix="stoopwatch-agent-home-",
                                       dir=request.state_dir.resolve().parent)
        env["HOME"] = home
        env["TMPDIR"] = home
        try:
            return await self._run_process(request, env, on_checkpoint, on_activity, on_evidence)
        finally:
            await asyncio.to_thread(shutil.rmtree, home, True)

    async def _run_process(self, request: AgentRequest, env: dict[str, str],
                           on_checkpoint: Checkpoint | None, on_activity: Activity | None,
                           on_evidence: EvidenceReader | None) -> AgentResult:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "stoopwatch.capabilities.hunch.agent_process", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=env, start_new_session=True,
        )
        assert process.stdin is not None and process.stdout is not None
        payload = asdict(request)
        payload.update(workspace=str(request.workspace.resolve()), state_dir=str(request.state_dir.resolve()))
        try:
            async with asyncio.timeout(request.timeout_seconds):
                process.stdin.write(encode_frame({"type": "start", "request": payload}))
                await process.stdin.drain()
                while True:
                    message = await read_frame(process.stdout)
                    kind = message.get("type")
                    if kind == "checkpoint":
                        checkpoint = message["checkpoint"].encode()
                        if on_checkpoint is not None:
                            await on_checkpoint(checkpoint)
                        process.stdin.write(encode_frame({"type": "ack"}))
                        await process.stdin.drain()
                    elif kind == "activity":
                        if on_activity is not None:
                            await on_activity({key: message[key] for key in
                                ("event", "model_calls", "tool_calls") if key in message})
                    elif kind == "evidence":
                        try:
                            if on_evidence is None or not request.sentry_evidence:
                                raise StoopwatchError("forbidden", "Sentry evidence is unavailable for this request")
                            value = await on_evidence(message.get("operation"), message.get("arguments"))
                            reply = {"type": "evidence_result", "result": value}
                        except StoopwatchError as error:
                            reply = {"type": "evidence_result", "error": {
                                "kind": error.kind, "message": error.safe_message}}
                        process.stdin.write(encode_frame(reply))
                        await process.stdin.drain()
                    elif kind == "result":
                        return AgentResult(message["summary"], message["usage"], message["provenance"],
                            InvestigationReport.model_validate(message["report"]) if message.get("report") else None)
                    elif kind == "error":
                        safe = {
                            "model_http_error": "The model endpoint rejected the request",
                            "model_response_error": "The model returned an unusable response",
                            "model_truncated": "The model response ended before completion",
                            "model_policy_refusal": "The model provider refused this request",
                            "model_context_window_exceeded": "The model context window was exceeded",
                            "model_connection_error": "The model response could not be received",
                            "agent_interrupted": "The investigation was interrupted; start a new request to retry",
                            "agent_timeout": "The configured investigation deadline expired",
                            "budget_exhausted": "The configured agent request limit was reached",
                            "invalid_request": "The agent configuration is invalid",
                            "operation_failed": "The investigation agent failed",
                            "invalid_report": "The investigation report could not satisfy the required format or evidence references",
                        }
                        code = message.get("kind", "operation_failed")
                        if code not in safe:
                            code = "operation_failed"
                        error = StoopwatchError(code, safe[code])
                        details = message.get("details", {})
                        error.details = {}
                        if isinstance(details.get("http_status"), int):
                            error.details["http_status"] = details["http_status"]
                        exception_type = details.get("exception_type")
                        if isinstance(exception_type, str) and exception_type.isascii() and exception_type.isidentifier():
                            error.details["exception_type"] = exception_type
                        if details.get("finish_reason") in {"length", "max_tokens", "max_output_tokens",
                            "sensitive", "content_filter", "network_error", "model_context_window_exceeded",
                            "refusal", "failed", "incomplete", "unknown"}:
                            error.details["finish_reason"] = details["finish_reason"]
                        raise error
                    else:
                        raise StoopwatchError("internal_error", "The agent protocol is invalid")
        except asyncio.IncompleteReadError:
            raise StoopwatchError("agent_interrupted", "The agent stopped without a completed result") from None
        except TimeoutError:
            raise StoopwatchError("agent_timeout", "The configured agent deadline expired") from None
        finally:
            await asyncio.shield(_stop(process))
