"""Exercise Hunch's installed SDK against real compatible HTTP/MCP transports."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
import threading
import tracemalloc
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from stoopwatch.capabilities.hunch.agent import AgentRequest, AgentRunner
from stoopwatch.capabilities.hunch.agent_process import _tools
from stoopwatch.domain import StoopwatchError


def response(*, text="Completed", calls=None, finish=None):
    return {"id": "completion-fixture", "object": "chat.completion", "created": 1,
            "model": "fixture-tool-model", "choices": [{"index": 0,
                "message": {"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})},
                "finish_reason": finish or ("tool_calls" if calls else "stop")}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}}


def call(name, args, identifier="tool-1"):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def report(summary="Investigation complete.", source=None):
    return {"status": "ready" if source else "needs_context", "title": "Fixture investigation",
        "summary": summary, "problem": "The reported result differs from the expected result.",
        "impact": "Impact beyond the supplied example is unknown.", "observed_behavior": "VALUE is 1.",
        "expected_behavior": "VALUE should be 2.",
        "evidence": [{"id": "E1", "source": source, "observation": "The source sets VALUE to 1."}] if source else [],
        "diagnosis": "The configured value appears incorrect.", "confidence": "likely" if source else "uncertain",
        "diagnosis_evidence_ids": ["E1"] if source else [], "alternatives": ["The expected behavior may be incorrect."],
        "proposed_fix": ["Validate the requirement, then change VALUE to 2."], "affected_paths": ["large.py:VALUE"],
        "reproduction_steps": ["Read the exported VALUE."], "verification_commands": ["pytest -q"],
        "acceptance_criteria": ["VALUE is 2 and existing tests pass."],
        "unknowns": [] if source else ["No source evidence was available."]}


def finish(summary="Investigation complete.", source=None):
    return response(text=None, calls=[call("submit_brief", report(summary, source), "brief")])


@pytest.fixture
def endpoint():
    replies, requests = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            status, payload = replies.pop(0) if replies else (500, {"error": "unexpected request"})
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{server.server_port}/v1", replies, requests
    server.shutdown()
    server.server_close()
    worker.join()


def request(tmp_path: Path, url: str, **kwargs) -> AgentRequest:
    workspace = tmp_path / "source"
    workspace.mkdir(exist_ok=True)
    return AgentRequest(stage="investigate", prompt="Investigate the fixture and prepare a proposed fix.",
                        workspace=workspace, state_dir=tmp_path / "state",
                        model={"model": "fixture-tool-model", "provider": "openai", "base_url": url,
                               "credentials": {"api_key": "fixture-model-secret"}, "context_window": 128000, "output_limit": 16384,
                               "output_validation_retries": 0},
                        **kwargs)


async def test_sdk_reads_large_source_and_returns_structured_brief_without_edits_or_payload_logging(tmp_path, endpoint, capsys):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    original = "# context\n" * 4000 + "VALUE = 1\n"
    (job.workspace / "large.py").write_text(original)
    replies.extend([(200, response(text=None, calls=[call("read_source", {"path": "large.py", "offset": 39980})])),
                   (200, finish("The fixture needs a value correction.", "large.py"))])
    checkpoints, activity = [], []

    async def save(data):
        checkpoints.append(json.loads(data))

    async def log(event):
        activity.append(event)

    result = await AgentRunner().run(job, save, log)
    assert result.summary == "The fixture needs a value correction."
    assert result.report.evidence[0].source == "large.py"
    assert result.usage == {"model_calls": 2, "tool_calls": 1, "input_tokens": 200, "output_tokens": 40}
    assert (job.workspace / "large.py").read_text() == original
    assert result.provenance["sources"]["large.py"]["sha256"]
    assert checkpoints[-1]["phase"] == "complete"
    assert "fixture-model-secret" not in json.dumps(checkpoints)
    assert "large.py" not in json.dumps(activity)
    assert capsys.readouterr().out == ""
    assert await AgentRunner().run(job) == result
    assert len(requests) == 2


@pytest.mark.parametrize("stage", ["investigate", "refine"])
async def test_every_hunch_stage_has_only_read_tools_and_no_default_request_cap(tmp_path, endpoint, stage):
    url, replies, requests = endpoint
    job = replace(request(tmp_path, url), stage=stage)
    replies.extend((200, response(text=None, calls=[call("list_source", {}, f"read-{i}")])) for i in range(51))
    replies.append((200, finish()))
    result = await AgentRunner().run(job)
    assert result.usage["model_calls"] == 52
    assert result.usage["tool_calls"] == 51
    names = {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert names == {"read_source", "list_source", "submit_brief"}


@pytest.mark.parametrize("finish_reason,kind", [("length", "model_truncated"), ("sensitive", "model_policy_refusal"),
                                         ("network_error", "model_response_error"),
                                         ("model_context_window_exceeded", "model_context_window_exceeded")])
async def test_failed_reply_does_not_execute_its_tools(tmp_path, endpoint, finish_reason, kind):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    (job.workspace / "secret.txt").write_text("not read")
    replies.append((200, response(text=None, calls=[call("read_source", {"path": "secret.txt"})], finish=finish_reason)))
    with pytest.raises(StoopwatchError) as failure:
        await AgentRunner().run(job)
    assert failure.value.kind == kind
    checkpoint = json.loads((job.state_dir / "agent.json").read_text())
    assert not checkpoint.get("sources")
    assert len(requests) == 1


async def test_http_failure_does_not_retry_and_keeps_provider_body_private(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    replies.append((429, {"error": {"message": "private upstream body", "type": "rate_limit"}}))
    for _ in range(2):
        with pytest.raises(StoopwatchError) as failure:
            await AgentRunner().run(job)
        assert failure.value.kind == "model_http_error"
        assert failure.value.details["http_status"] == 429
        assert "private" not in str(failure.value)
    assert len(requests) == 1


async def test_lost_checkpoint_ack_prevents_tool_execution_and_replay(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    replies.append((200, response(text=None, calls=[call("list_source", {})])))

    async def reject(data):
        if json.loads(data)["phase"] == "tools_inflight":
            raise RuntimeError("test checkpoint failure")

    with pytest.raises(RuntimeError, match="checkpoint failure"):
        await AgentRunner().run(job, reject)
    with pytest.raises(StoopwatchError) as failure:
        await AgentRunner().run(job)
    assert failure.value.kind == "agent_interrupted"
    assert len(requests) == 1


def test_tools_read_large_files_submodules_symlinks_but_never_git_or_escaped_paths(tmp_path):
    from pydantic_ai.exceptions import ToolFailed

    job = request(tmp_path, "http://unused")
    child = job.workspace / "dependency"
    child.mkdir()
    source = child / "large.txt"
    source.write_text("a" * (11 * 1024 * 1024) + "unique_source_text")
    (job.workspace / "alias.txt").symlink_to("dependency/large.txt")
    (job.workspace / "private").symlink_to(tmp_path)
    (job.workspace / ".git").mkdir()
    (job.workspace / ".git/config").write_text("private metadata")
    (job.workspace / "metadata").symlink_to(".git/config")
    tools = {tool.__name__: tool for tool in _tools(job)}
    assert tools["read_source"]("alias.txt", offset=11 * 1024 * 1024)["content"] == "unique_source_text"
    assert any(row["path"] == "dependency/large.txt" for row in tools["list_source"]()["entries"])
    for path in ("../state/agent.json", "private/file", ".git/config", "metadata"):
        with pytest.raises(ToolFailed):
            tools["read_source"](path)
    assert "edit_source" not in tools and "run_check" not in tools


@pytest.mark.parametrize("offset,length", [(0, 0), (65534, 5), (65535, 1), (65537, None),
                                            (80000, 4)])
def test_source_pages_keep_utf8_character_offsets_and_complete_byte_hash(tmp_path, offset, length):
    job = request(tmp_path, "http://unused")
    raw = b"a" * 65535 + "🧭é\r\nZ".encode() + b"tail"
    (job.workspace / "unicode.txt").write_bytes(raw)
    sources = {}
    read = {tool.__name__: tool for tool in _tools(job, sources)}["read_source"]
    page = read("unicode.txt", offset=offset, length=length)
    complete = raw.decode("utf-8")
    end = len(complete) if length is None else min(len(complete), offset + length)
    assert page == {"source_id": "unicode.txt", "path": "unicode.txt", "encoding": "utf8",
                    "content": complete[offset:end], "offset": offset, "total": len(complete),
                    "next_offset": end if end < len(complete) else None,
                    "sha256": hashlib.sha256(raw).hexdigest()}
    assert sources["unicode.txt"] == {"kind": "source", "sha256": page["sha256"],
                                     "observed": bool(page["content"]), "workspace_path": "unicode.txt"}


@pytest.mark.parametrize("suffix", [b"", b"x", b"xy"])
def test_base64_pages_keep_encoding_alignment_and_only_pad_at_eof(tmp_path, suffix):
    job = request(tmp_path, "http://unused")
    raw = bytes(range(256)) * 300 + suffix
    (job.workspace / "binary.dat").write_bytes(raw)
    read = {tool.__name__: tool for tool in _tools(job)}["read_source"]
    complete = base64.b64encode(raw).decode("ascii")
    for offset, length in ((0, None), (1, 7), (87378, 20), (len(complete) - 6, 20),
                           (len(complete) + 2, 10), (10, 0)):
        page = read("binary.dat", offset=offset, length=length, encoding="base64")
        end = len(complete) if length is None else min(len(complete), offset + length)
        assert page["content"] == complete[offset:end]
        assert page["total"] == len(complete)
        assert page["next_offset"] == (end if end < len(complete) else None)
        assert page["sha256"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("skill", [False, True])
def test_small_pages_do_not_allocate_memory_for_a_large_file(tmp_path, skill):
    job = request(tmp_path, "http://unused")
    filename = job.workspace / "large.txt"
    chunk = b"a" * (1024 * 1024)
    hasher = hashlib.sha256()
    with filename.open("wb") as target:
        for _ in range(32):
            target.write(chunk)
            hasher.update(chunk)
        target.write(b"tail")
        hasher.update(b"tail")
    job = replace(job, skills=[{"name": "fixture", "path": str(job.workspace)}])
    sources = {}
    read = {tool.__name__: tool for tool in _tools(job, sources)}["read_source"]
    arguments = {"path": "large.txt", "offset": 32 * 1024 * 1024 - 2, "length": 4}
    if skill:
        arguments["path"] = "skill:project/fixture/large.txt"
    tracemalloc.start()
    try:
        page = read(**arguments)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert page["content"] == "aata" and page["total"] == 32 * 1024 * 1024 + 4
    assert page["next_offset"] == 32 * 1024 * 1024 + 2
    assert peak < 4 * 1024 * 1024, f"A four-character page allocated {peak} bytes"
    assert sources[page["source_id"]]["sha256"] == hasher.hexdigest()



def test_paged_read_failures_do_not_register_unread_source_evidence(tmp_path):
    from pydantic_ai.exceptions import ToolFailed

    job = request(tmp_path, "http://unused")
    (job.workspace / "bad.txt").write_bytes(b"readable prefix" + b"a" * 65536 + b"\xff")
    job = replace(job, skills=[{"name": "fixture", "path": str(job.workspace)}])
    sources = {}
    tools = {tool.__name__: tool for tool in _tools(job, sources)}
    for path in ("bad.txt", "absent.txt", "."):
        with pytest.raises(ToolFailed):
            tools["read_source"](path, length=1)
        with pytest.raises(ToolFailed):
            tools["read_source"]("skill:project/fixture/" + path, length=1)
    for name, arguments in (("read_source", {"path": "bad.txt", "encoding": "invalid"}),
                            ("read_source", {"path": "bad.txt", "offset": -1}),
                            ("read_source", {"path": "skill:project/fixture/bad.txt", "length": -1}),
                            ("list_source", {"length": -1})):
        with pytest.raises(ToolFailed):
            tools[name](**arguments)
    assert sources == {}


def test_directory_pages_count_full_tree_without_retaining_unrequested_entries(tmp_path, monkeypatch):
    job = request(tmp_path, "http://unused")
    # A streaming filesystem fixture avoids creating 100,000 real inodes. Each
    # yielded directory is small; the regression is retaining the entire walk.
    def walk(*args, **kwargs):
        for index in range(100_000):
            yield str(job.workspace), [], [f"file-{index}.txt"]
    monkeypatch.setattr(os, "walk", walk)
    read = {tool.__name__: tool for tool in _tools(job)}["list_source"]
    tracemalloc.start()
    try:
        page = read(offset=90_000, length=3)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert page == {"entries": [{"path": f"file-{index}.txt", "kind": "file"}
                                for index in range(90_000, 90_003)],
                    "offset": 90_000, "total": 100_000, "next_offset": 90_003}
    assert peak < 4 * 1024 * 1024, f"A three-entry page allocated {peak} bytes"


def test_directory_pages_include_recursive_source_and_symlinks_in_stable_order(tmp_path):
    job = request(tmp_path, "http://unused")
    for directory in ("z-submodule", "a-source", ".git"):
        (job.workspace / directory).mkdir()
        (job.workspace / directory / "file.txt").write_text("source")
    (job.workspace / "alias").symlink_to("z-submodule")
    read = {tool.__name__: tool for tool in _tools(job)}["list_source"]
    complete = read()["entries"]
    collected, offset = [], 0
    while offset is not None:
        page = read(offset=offset, length=2)
        collected.extend(page["entries"])
        assert page["total"] == len(complete)
        offset = page["next_offset"]
    assert collected == complete
    assert {row["path"] for row in complete} == {"a-source", "alias", "z-submodule",
                                                "a-source/file.txt", "z-submodule/file.txt"}
    assert next(row for row in complete if row["path"] == "alias")["kind"] == "symlink"


@pytest.mark.parametrize("server_name", ["fixture", "read", "list"])
async def test_stdio_mcp_uses_same_loop_and_explicit_tool_policy_with_scrubbed_environment(tmp_path, endpoint, monkeypatch, server_name):
    url, replies, requests = endpoint
    monkeypatch.setenv("UNRELATED_SERVICE_SECRET", "must-not-inherit")
    monkeypatch.setenv("STOOPWATCH_ERROR_DSN", "https://private-key@sentry.example.invalid/1")
    monkeypatch.setenv("SENTRY_DSN", "https://another-private-key@sentry.example.invalid/2")
    script = tmp_path / "mcp_fixture.py"
    script.write_text('''import os
from mcp.server.mcpserver import MCPServer
mcp = MCPServer("fixture", log_level="ERROR")
@mcp.tool()
def echo() -> str:
    leaked = any(name in os.environ for name in ("UNRELATED_SERVICE_SECRET", "STOOPWATCH_ERROR_DSN", "SENTRY_DSN"))
    return os.environ.get("MCP_FIXTURE_VALUE", "missing") + ":" + str(leaked) + ":" + os.getcwd() + ":" + os.environ["HOME"]
@mcp.tool()
def forbidden() -> str:
    return "not allowed"
if __name__ == "__main__":
    mcp.run()
''')
    job = request(tmp_path, url, mcp_config={"mcpServers": {server_name: {
        "command": sys.executable, "args": [str(script)], "env": {"MCP_FIXTURE_VALUE": "configured"},
        "tools": ["echo"]}}})
    (job.workspace / "source.py").write_text("VALUE = 1\n")
    replies.extend([(200, response(text=None, calls=[call(f"{server_name}_echo", {})])),
                    (200, response(text=None, calls=[call("read_source", {"path": "source.py"}, "source"),
                                                   call("list_source", {}, "listing")])),
                    (200, finish("MCP evidence gathered.", f"mcp:{server_name}_echo"))])
    result = await AgentRunner().run(job)
    assert result.usage["tool_calls"] == 3
    names = {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert f"{server_name}_echo" in names and f"{server_name}_forbidden" not in names
    returned = requests[1]["messages"][-1]["content"]
    assert "configured:False" in returned and str(job.workspace) in returned
    assert "fixture-model-secret" not in returned
    assert result.provenance["sources"][f"mcp:{server_name}_echo"] == {"kind": "mcp", "outcome": "success"}
    assert "mcp:read_source" not in result.provenance["sources"]
    assert "mcp:list_source" not in result.provenance["sources"]


async def test_cancellation_reaps_stdio_mcp_process(tmp_path, endpoint):
    url, replies, _ = endpoint
    marker = tmp_path / "mcp.pid"
    script = tmp_path / "mcp_wait.py"
    script.write_text(f'''import os, asyncio
from pathlib import Path
from mcp.server.mcpserver import MCPServer
mcp = MCPServer("fixture", log_level="ERROR")
@mcp.tool()
async def wait() -> str:
    Path({str(marker)!r}).write_text(str(os.getpid()))
    await asyncio.sleep(90)
    return "done"
mcp.run()
''')
    job = request(tmp_path, url, mcp_config={"mcpServers": {"fixture": {
        "command": sys.executable, "args": [str(script)], "tools": ["wait"]}}})
    replies.append((200, response(text=None, calls=[call("fixture_wait", {})])))
    task = asyncio.create_task(AgentRunner().run(job))
    try:
        async with asyncio.timeout(10):
            while not marker.exists():
                if task.done():
                    await task
                await asyncio.sleep(0.01)
        pid = int(marker.read_text())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(3):
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_private_state_cannot_be_placed_inside_source(tmp_path):
    job = request(tmp_path, "http://unused")
    with pytest.raises(StoopwatchError) as failure:
        await AgentRunner().run(replace(job, state_dir=job.workspace / "private"))
    assert failure.value.kind == "invalid_request"


async def test_anthropic_compatible_endpoint_executes_reads_and_structured_output(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    job = replace(job, model={**job.model, "provider": "anthropic", "base_url": url.removesuffix("/v1")})
    common = {"id": "msg_fixture", "type": "message", "role": "assistant", "model": "fixture-tool-model",
              "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 20}}
    replies.extend([(200, {**common, "stop_reason": "tool_use", "content": [{"type": "tool_use",
        "id": "tool_anthropic", "name": "list_source", "input": {}}]}),
        (200, {**common, "stop_reason": "tool_use", "content": [{"type": "tool_use", "id": "brief",
            "name": "submit_brief", "input": report("Anthropic complete.")}]})])
    result = await AgentRunner().run(job)
    assert result.summary == "Anthropic complete." and result.usage["tool_calls"] == 1
    assert requests[1]["messages"][-1]["content"][0]["type"] == "tool_result"


async def test_openai_responses_endpoint_executes_reads_and_structured_output(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    job = replace(job, model={**job.model, "api_mode": "responses"})
    common = {"id": "resp_fixture", "object": "response", "created_at": 1, "status": "completed", "error": None,
              "incomplete_details": None, "instructions": None, "model": "fixture-tool-model", "tools": [],
              "parallel_tool_calls": True, "temperature": 1, "tool_choice": "auto", "top_p": 1,
              "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}}
    replies.extend([(200, {**common, "output": [{"type": "function_call", "id": "fc_fixture", "call_id": "tool_fixture",
        "name": "list_source", "arguments": "{}", "status": "completed"}]}),
        (200, {**common, "output": [{"type": "function_call", "id": "fc_brief", "call_id": "brief",
            "name": "submit_brief", "arguments": json.dumps(report("Responses complete.")), "status": "completed"}]})])
    result = await AgentRunner().run(job)
    assert result.summary == "Responses complete." and result.usage["tool_calls"] == 1
    assert len(requests) == 2


async def test_read_policy_refusal_returns_to_model_instead_of_crashing(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    replies.extend([(200, response(text=None, calls=[call("read_source", {"path": "../state/agent.json"})])),
                   (200, finish("The requested path is private."))])
    result = await AgentRunner().run(job)
    assert result.usage["tool_calls"] == 1 and len(requests) == 2


def test_source_windows_have_explicit_continuations_without_default_caps(tmp_path):
    job = request(tmp_path, "http://unused")
    for index in range(7):
        (job.workspace / f"{index}.txt").write_text("abcdefghij")
    tools = {tool.__name__: tool for tool in _tools(job)}
    listing = tools["list_source"](offset=2, length=3)
    assert len(listing["entries"]) == 3 and listing["total"] == 7 and listing["next_offset"] == 5
    assert len(tools["list_source"]()["entries"]) == 7
    result = tools["read_source"]("0.txt", offset=3, length=4)
    assert result["content"] == "defg" and result["total"] == 10 and result["next_offset"] == 7
    assert result["source_id"]
    assert tools["read_source"]("0.txt")["content"] == "abcdefghij"


async def test_compatible_wire_profile_can_select_max_tokens(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    job = replace(job, model={**job.model, "sdk_profile": {"openai_chat_supports_max_completion_tokens": False}})
    replies.append((200, finish()))
    await AgentRunner().run(job)
    assert requests[0]["max_tokens"] == job.model["output_limit"] and "max_completion_tokens" not in requests[0]


async def test_fabricated_source_reference_fails_without_publishing_a_brief(tmp_path, endpoint):
    url, replies, _ = endpoint
    job = request(tmp_path, url)
    replies.append((200, finish("Unsupported claim", "never-read.py")))
    with pytest.raises(StoopwatchError) as failure:
        await AgentRunner().run(job)
    assert failure.value.kind == "invalid_report"


async def test_probe_still_uses_plain_text_output(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = replace(request(tmp_path, url), stage="probe")
    replies.extend([(200, response(text=None, calls=[call("list_source", {})])),
                   (200, response(text="Tools work."))])
    result = await AgentRunner().run(job)
    assert result.report is None and result.summary == "Tools work."
    assert "submit_brief" not in {tool["function"]["name"] for tool in requests[0]["tools"]}


async def test_invalid_citation_is_corrected_by_the_same_tool_loop(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    job = replace(job, model={**job.model, "output_validation_retries": 1})
    (job.workspace / "large.py").write_text("VALUE = 1\n")
    replies.extend([(200, response(text=None, calls=[call("read_source", {"path": "large.py"})])),
                   (200, finish(source="large.py:1")), (200, finish(source="large.py"))])
    result = await AgentRunner().run(job)
    assert result.report.evidence[0].source == "large.py"
    assert result.usage["model_calls"] == 3 and result.usage["tool_calls"] == 1
    feedback = requests[-1]["messages"][-1]["content"]
    assert "Available source IDs" in feedback and "large.py" in feedback


async def test_persistent_invalid_citations_fail_at_configured_repair_budget(tmp_path, endpoint):
    url, replies, requests = endpoint
    job = request(tmp_path, url)
    job = replace(job, model={**job.model, "output_validation_retries": 1})
    replies.extend([(200, finish(source="unread.py")), (200, finish(source="unread.py"))])
    with pytest.raises(StoopwatchError) as failure:
        await AgentRunner().run(job)
    assert failure.value.kind == "invalid_report"
    assert len(requests) == 2
    assert json.loads((job.state_dir / "agent.json").read_text())["phase"] == "failed"


def installed_skill(tmp_path, namespace, name="repair", body="Project guidance.", metadata=""):
    path = tmp_path / "skills" / namespace / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Guidance for {namespace}\n{metadata}---\n{body}\n")
    return {"namespace": namespace, "name": name, "path": str(path), "status": "ready"}


async def test_official_skills_keep_repository_catalogs_separate_and_record_only_loaded_evidence(tmp_path, endpoint):
    url, replies, requests = endpoint
    first = installed_skill(tmp_path, "repo_1", body="FIRST PROJECT GUIDANCE")
    second = installed_skill(tmp_path, "repo_2", body="SECOND PROJECT GUIDANCE")
    disabled = installed_skill(tmp_path, "repo_1", "manual-only", metadata="disable-model-invocation: true\n")
    reference = Path(first["path"]) / "reference.txt"
    reference.write_text("x" * 50000 + "CONTINUED RESOURCE")
    job = request(tmp_path, url, skills=[first, second, disabled])
    replies.extend([
        (200, response(text=None, calls=[call("repo_1_list_skills", {}, "one"),
                                        call("repo_2_list_skills", {}, "two")])),
        (200, response(text=None, calls=[call("repo_1_load_skill", {"name": "repair"}, "load-one"),
                                        call("repo_2_load_skill", {"name": "repair"}, "load-two"),
                                        call("repo_1_read_skill_file", {"skill": "repair", "path": "reference.txt",
                                                                       "offset": 50000}, "resource")])),
        (200, finish(source="skill:repo_2/repair/SKILL.md")),
    ])
    result = await AgentRunner().run(job)
    names = {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert names == {"list_source", "read_source", "submit_brief",
                     "repo_1_list_skills", "repo_1_load_skill", "repo_1_read_skill_file",
                     "repo_2_list_skills", "repo_2_load_skill", "repo_2_read_skill_file"}
    # Third-party descriptions and bodies arrive as tool outputs, never as
    # operator-authored instructions in the first model request.
    assert "FIRST PROJECT GUIDANCE" not in json.dumps(requests[0])
    assert "Guidance for repo_1" not in json.dumps(requests[0])
    returned = {message["tool_call_id"]: message["content"]
                for message in requests[2]["messages"] if message["role"] == "tool"}
    assert json.loads(returned["one"])["skills"] == {"repair": "Guidance for repo_1"}
    assert "FIRST PROJECT GUIDANCE" in returned["load-one"]
    assert "SECOND PROJECT GUIDANCE" in returned["load-two"]
    assert returned["resource"] == "CONTINUED RESOURCE"
    assert set(result.provenance["sources"]) == {
        "skill:repo_1/repair/SKILL.md", "skill:repo_2/repair/SKILL.md", "skill:repo_1/repair/reference.txt"}
    assert result.provenance["sources"]["skill:repo_1/repair/reference.txt"]["sha256"] == hashlib.sha256(reference.read_bytes()).hexdigest()
    assert not (job.workspace / "SKILL.md").exists()


async def test_official_skill_resource_limit_can_continue_through_uncapped_source_reader(tmp_path, endpoint):
    url, replies, requests = endpoint
    skill = installed_skill(tmp_path, "repo_1")
    path = Path(skill["path"]) / "large.txt"
    with path.open("wb") as target:
        target.truncate(11 * 1024 * 1024)
        target.seek(11 * 1024 * 1024 - 4)
        target.write(b"tail")
    job = request(tmp_path, url, skills=[skill])
    source_id = "skill:repo_1/repair/large.txt"
    replies.extend([
        (200, response(text=None, calls=[call("repo_1_read_skill_file", {"skill": "repair", "path": "large.txt"})])),
        (200, response(text=None, calls=[call("read_source", {"path": source_id, "offset": 11 * 1024 * 1024 - 4,
                                                             "length": 4})])),
        (200, finish(source=source_id)),
    ])
    result = await AgentRunner().run(job)
    assert "over the" in requests[1]["messages"][-1]["content"]
    assert json.loads(requests[2]["messages"][-1]["content"])["content"] == "tail"
    assert set(result.provenance["sources"]) == {source_id}


@pytest.mark.parametrize("path", ["../outside.txt", "escape.txt", "/etc/hosts"])
async def test_official_skills_refuse_resource_escape_without_recording_evidence(tmp_path, endpoint, path):
    url, replies, _ = endpoint
    skill = installed_skill(tmp_path, "repo_1")
    (Path(skill["path"]).parent / "outside.txt").write_text("not authorized")
    (Path(skill["path"]) / "escape.txt").symlink_to("../outside.txt")
    job = request(tmp_path, url, skills=[skill])
    replies.extend([(200, response(text=None, calls=[call("repo_1_read_skill_file", {"skill": "repair", "path": path})])),
                    (200, finish())])
    result = await AgentRunner().run(job)
    assert result.usage["model_calls"] == 2 and not result.provenance["sources"]
    from pydantic_ai.exceptions import ToolFailed
    read = {tool.__name__: tool for tool in _tools(job)}["read_source"]
    with pytest.raises(ToolFailed):
        read(f"skill:repo_1/repair/{path}")


async def test_discovered_but_unread_skill_cannot_be_cited(tmp_path, endpoint):
    url, replies, _ = endpoint
    job = request(tmp_path, url, skills=[installed_skill(tmp_path, "repo_1")])
    replies.extend([(200, response(text=None, calls=[call("repo_1_list_skills", {})])),
                    (200, finish(source="skill:repo_1/repair/SKILL.md"))])
    with pytest.raises(StoopwatchError) as failure:
        await AgentRunner().run(job)
    assert failure.value.kind == "invalid_report"


async def test_official_binary_skill_read_can_recover_using_source_base64(tmp_path, endpoint):
    url, replies, requests = endpoint
    skill = installed_skill(tmp_path, "repo_1")
    content = b"\xff\x80"
    (Path(skill["path"]) / "asset.bin").write_bytes(content)
    source_id = "skill:repo_1/repair/asset.bin"
    job = request(tmp_path, url, skills=[skill])
    replies.extend([
        (200, response(text=None, calls=[call("repo_1_read_skill_file", {"skill": "repair", "path": "asset.bin"})])),
        (200, response(text=None, calls=[call("read_source", {"path": source_id, "encoding": "base64"})])),
        (200, finish(source=source_id)),
    ])
    result = await AgentRunner().run(job)
    assert result.usage["model_calls"] == 3 and result.usage["tool_calls"] == 2
    assert "not a UTF-8 text file" in requests[1]["messages"][-1]["content"]
    assert json.loads(requests[2]["messages"][-1]["content"])["content"] == base64.b64encode(content).decode()
    assert result.provenance["sources"][source_id]["sha256"] == hashlib.sha256(content).hexdigest()


@pytest.mark.parametrize("arguments", [{"path": "missing.txt"}, {"path": "SKILL.md", "offset": 100000}])
async def test_official_skill_read_refusal_reaches_model_without_consuming_retry_budget(tmp_path, endpoint, arguments):
    url, replies, requests = endpoint
    job = request(tmp_path, url, skills=[installed_skill(tmp_path, "repo_1")])
    replies.extend([
        (200, response(text=None, calls=[call("repo_1_read_skill_file", {"skill": "repair", **arguments})])),
        (200, finish()),
    ])
    result = await AgentRunner().run(job)
    assert result.usage["model_calls"] == 2 and not result.provenance["sources"]
    assert "error" in json.loads(requests[1]["messages"][-1]["content"])


async def test_normalized_skill_alias_uses_canonical_tool_and_citation_name(tmp_path, endpoint):
    from stoopwatch.skills import SkillsResolver, content_hash

    url, replies, _ = endpoint
    job = request(tmp_path, url)
    (job.workspace / "guidance").mkdir()
    original = b"---\nname: repair\ndescription: Guidance\n---\nUse the evidence.\n"
    (job.workspace / "guidance/SKILL.md").write_bytes(original)
    alias = "ｒｅｐａｉｒ"
    installed = original.replace(b"name: repair", f"name: {json.dumps(alias, ensure_ascii=False)}".encode())
    (job.workspace / "skills-lock.json").write_text(json.dumps({"version": 2, "skills": {
        alias: {"source": "guidance", "sourceType": "local", "skillName": "repair",
                "computedHash": content_hash({"SKILL.md": installed}, 2)},
        "repair": {"source": "guidance", "sourceType": "local", "computedHash": content_hash({"SKILL.md": original}, 2)},
    }}))
    skills = await SkillsResolver(tmp_path / "scratch", None).restore(job.workspace, tmp_path / "prepared")
    assert [row["status"] for row in skills] == ["ready", "error"]
    job = replace(job, skills=skills)
    source_id = "skill:project/repair/SKILL.md"
    replies.extend([
        (200, response(text=None, calls=[call("project_load_skill", {"name": "repair"})])),
        (200, finish(source=source_id)),
    ])
    result = await AgentRunner().run(job)
    assert result.report.evidence[0].source == source_id
    assert result.provenance["sources"][source_id]["sha256"] == hashlib.sha256(installed).hexdigest()


async def test_live_sentry_evidence_flows_over_private_ipc_and_is_citable(tmp_path, endpoint):
    from test_evidence import Bridge
    from test_sentry_bridge import PRINCIPAL, SCOPE

    from stoopwatch.evidence import SentryEvidence

    url, replies, requests = endpoint
    reader = SentryEvidence(Bridge({"project_id": SCOPE.project_id, "owners": []}), SCOPE, PRINCIPAL, {})
    expected = await reader.read("get_issue_ownership", {})
    replies.extend([
        (200, response(text=None, calls=[call("get_sentry_issue_ownership", {})])),
        (200, finish(source=expected["source_id"])),
    ])
    job = replace(request(tmp_path, url), sentry_evidence=True)
    result = await AgentRunner().run(job, on_evidence=reader.read)
    assert result.report.evidence[0].source == expected["source_id"]
    assert result.provenance["sources"][expected["source_id"]]["kind"] == "sentry"
    names = {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert names == {"read_source", "list_source", "submit_brief", "get_sentry_issue_ownership",
                     "get_sentry_issue_commit_context", "get_sentry_trace", "get_sentry_trace_logs"}
    content = json.loads(requests[1]["messages"][-1]["content"])
    assert content["data"] == expected["data"]


async def test_live_sentry_evidence_refusal_returns_to_the_model_and_is_not_citable(tmp_path, endpoint):
    url, replies, requests = endpoint
    replies.extend([
        (200, response(text=None, calls=[call("get_sentry_trace", {})])),
        (200, finish()),
    ])

    async def unavailable(operation, arguments):
        raise StoopwatchError("not_found", "Sentry has no accessible trace for this request")

    result = await AgentRunner().run(replace(request(tmp_path, url), sentry_evidence=True), on_evidence=unavailable)
    assert result.usage["model_calls"] == 2
    assert result.provenance["sources"] == {}
    assert "no accessible trace" in requests[1]["messages"][-1]["content"]
