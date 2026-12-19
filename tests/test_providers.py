"""Native provider configuration and real SDK wire-format round trips."""
from dataclasses import replace

import pytest
from pydantic_ai.messages import ModelResponse
from test_agent import call, endpoint, request, response  # noqa: F401

from stoopwatch.capabilities.hunch.agent import AgentRunner
from stoopwatch.capabilities.hunch.agent_process import _check_finish_reason
from stoopwatch.config import ModelOptions, ModelProfile
from stoopwatch.domain import StoopwatchError
from stoopwatch.providers import (
    build_model,
    get_provider,
    provider_catalog,
    resolve_profile_credentials,
    validate_profile,
)


@pytest.mark.parametrize("descriptor", [row for row in provider_catalog() if row["available"]], ids=lambda row: row["id"])
async def test_every_available_provider_constructs_native_model_and_closes_resources(descriptor):
    provider = descriptor["id"]
    auth = next((mode for mode in descriptor["auth_modes"] if mode["id"] == "api_key"), descriptor["auth_modes"][0])
    options = {item["name"]: item.get("default") or ("us-east-1" if item["name"] == "region_name" else "fixture")
               for item in descriptor["option_fields"] if item["required"]}
    config = {"provider": provider, "model": "openai/gpt-4.1" if provider == "openrouter" else "fixture-tool-model",
              "auth_mode": auth["id"], "credentials": {item["name"]: "fixture" for item in auth["fields"] if item["required"]},
              "provider_options": options, "context_window": 128000, "output_limit": 16384}
    if provider == "google-vertex":
        import json

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        config["credentials"]["service_account_json"] = json.dumps({"type": "service_account", "project_id": "fixture",
            "private_key_id": "fixture", "private_key": key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(),
            "client_email": "fixture@fixture.iam.gserviceaccount.com", "token_uri": "https://oauth2.googleapis.com/token"})
    if provider == "cloudflare":
        config["provider_options"]["account_id"] = "fixture"
    if provider == "bedrock-mantle":
        config.update(model="openai.gpt-oss-20b", api_mode="responses")
    if descriptor["base_url_required"] or provider == "gateway":
        config["base_url"] = "https://fixture.invalid/v1"
    model, resources, settings = await build_model(config)
    try:
        async with model:
            if "max_retries" in model.unsupported_settings:
                assert "max_retries" not in settings
            else:
                assert settings["max_retries"] == 0
            assert settings["max_tokens"] == 16384
            assert model.model_name == config["model"]
    finally:
        await resources.close()


def test_registry_rejects_unknown_options_authentication_and_credential_fields():
    with pytest.raises(StoopwatchError) as failure:
        ModelOptions(provider="missing", model="m")
    assert "provider" in failure.value.details["field_errors"]
    with pytest.raises(StoopwatchError):
        ModelOptions(provider="bedrock", model="m", auth_mode="aws_keys", provider_options={"region_name": "us-east-1", "profile_name": "host-admin"})
    with pytest.raises(StoopwatchError):
        ModelOptions(provider="openai-chatgpt", model="m")
    profile = ModelOptions(provider="openai", model="m")
    with pytest.raises(StoopwatchError) as failure:
        validate_profile(profile, {"api_key": "secret", "service_account_json": "wrong"})
    assert "credentials.service_account_json" in failure.value.details["field_errors"]


def test_named_credentials_preserve_deployment_secret_references(monkeypatch):
    monkeypatch.setenv("TEST_PROVIDER_KEY", "explicit-secret")
    legacy = ModelProfile(provider="openai", model="m", api_key={"kind": "env", "name": "TEST_PROVIDER_KEY"})
    named = ModelProfile(provider="openai", model="m", credentials={"api_key": {"kind": "env", "name": "TEST_PROVIDER_KEY"}})
    assert resolve_profile_credentials(legacy) == resolve_profile_credentials(named) == {"api_key": "explicit-secret"}
    with pytest.raises(StoopwatchError):
        resolve_profile_credentials(legacy.model_copy(update={"credentials": named.credentials}))


@pytest.mark.parametrize("raw", ["STOP", "COMPLETE", "end_turn"])
def test_sdk_normalized_finish_reason_accepts_native_provider_labels(raw):
    _check_finish_reason(ModelResponse(parts=[], finish_reason="stop", provider_details={"finish_reason": raw}))


def native_replies(provider):
    if provider == "google-interactions":
        def reply(steps, status):
            return {"steps": steps, "status": status, "model": "gemini-3-flash-preview",
                    "usage": {"total_input_tokens": 100, "total_output_tokens": 20}}
        return [reply([{"type": "function_call", "id": "tool-1", "name": "read_source", "arguments": {"path": "source.txt"}}], "requires_action"),
                reply([{"type": "model_output", "content": [{"type": "text", "text": "native tool succeeded"}]}], "completed")]
    if provider in {"google", "google-vertex-express"}:
        def reply(part):
            return {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 20, "totalTokenCount": 120}}
        return [reply({"functionCall": {"name": "read_source", "args": {"path": "source.txt"}}}), reply({"text": "native tool succeeded"})]
    if provider == "anthropic":
        def reply(content, reason):
            return {"id": "msg-fixture", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
                    "content": content, "stop_reason": reason, "usage": {"input_tokens": 100, "output_tokens": 20}}
        return [reply([{"type": "tool_use", "id": "tool-1", "name": "read_source", "input": {"path": "source.txt"}}], "tool_use"),
                reply([{"type": "text", "text": "native tool succeeded"}], "end_turn")]
    if provider == "cohere":
        def reply(message, reason):
            return {"id": "fixture", "message": {"role": "assistant", **message}, "finish_reason": reason,
                    "usage": {"tokens": {"input_tokens": 100, "output_tokens": 20},
                              "billed_units": {"input_tokens": 100, "output_tokens": 20}}}
        return [reply({"tool_calls": [call("read_source", {"path": "source.txt"})]}, "TOOL_CALL"),
                reply({"content": [{"type": "text", "text": "native tool succeeded"}]}, "COMPLETE")]
    if provider == "bedrock":
        def reply(content, reason):
            return {"output": {"message": {"role": "assistant", "content": [content]}}, "stopReason": reason,
                    "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}, "metrics": {"latencyMs": 1}}
        return [reply({"toolUse": {"toolUseId": "tool-1", "name": "read_source", "input": {"path": "source.txt"}}}, "tool_use"),
                reply({"text": "native tool succeeded"}, "end_turn")]
    return [response(text=None, calls=[call("read_source", {"path": "source.txt"})]), response(text="native tool succeeded")]


@pytest.mark.parametrize("provider", ["anthropic", "google", "google-vertex-express", "google-interactions", "cloudflare", "bedrock", "azure", "groq", "mistral", "cohere", "openrouter", "huggingface"])
async def test_native_sdk_tool_round_trip_and_usage(tmp_path, endpoint, provider):  # noqa: F811
    url, replies, requests = endpoint
    model = {**request(tmp_path, url).model, "provider": provider}
    if provider == "bedrock":
        model.update(auth_mode="aws_keys", provider_options={"region_name": "us-east-1"},
                     credentials={"aws_access_key_id": "fixture", "aws_secret_access_key": "fixture"})
        model.pop("api_key")
    elif provider == "azure":
        model["provider_options"] = {"api_version": "2025-01-01-preview"}
    if provider == "openrouter":
        model["model"] = "openai/gpt-4.1"
    if provider == "google-interactions":
        model["model"] = "gemini-3-flash-preview"
    if provider == "cloudflare":
        model.update(model="@cf/meta/llama-4-scout-17b-16e-instruct", provider_options={"account_id": "fixture"})
    if provider in {"google", "google-vertex-express"}:
        model["model"] = "gemini-2.5-flash"
    job = replace(request(tmp_path, url), stage="probe", model=model, max_iterations=3, timeout_seconds=30)
    (job.workspace / "source.txt").write_text("private native fixture source")
    payloads = native_replies(provider)
    if provider == "openrouter":
        for payload in payloads:
            payload["provider"] = "OpenAI"
    replies.extend((200, payload) for payload in payloads)
    result = await AgentRunner().run(job)
    assert result.summary == "native tool succeeded"
    assert result.usage == {"model_calls": 2, "tool_calls": 1, "input_tokens": 200, "output_tokens": 40}
    assert len(requests) == 2
    assert result.provenance["sources"]["source.txt"]["sha256"]
    assert get_provider(provider).available


@pytest.mark.parametrize("provider", ["google", "groq", "mistral", "cohere", "huggingface"])
async def test_native_http_errors_do_not_retry_or_expose_provider_body(tmp_path, endpoint, provider):  # noqa: F811
    url, replies, requests = endpoint
    model = {**request(tmp_path, url).model, "provider": provider}
    replies.append((429, {"error": {"message": "private upstream secret", "code": 429, "status": "RESOURCE_EXHAUSTED"}}))
    job = replace(request(tmp_path, url), stage="probe", model=model, max_iterations=3, timeout_seconds=20)
    with pytest.raises(StoopwatchError) as failure:
        await AgentRunner().run(job)
    assert len(requests) == 1
    assert "private" not in str(failure.value)
    assert failure.value.details.get("http_status") == 429


@pytest.mark.parametrize("fail", [False, True])
async def test_xai_native_grpc_tool_loop_and_disabled_retries(tmp_path, fail):
    import grpc
    from xai_sdk.proto import chat_pb2, chat_pb2_grpc, sample_pb2, usage_pb2
    requests = []

    class Fixture(chat_pb2_grpc.ChatServicer):
        async def GetCompletion(self, request, context):
            requests.append(request)
            if fail:
                await context.abort(grpc.StatusCode.UNAVAILABLE, "private upstream secret")
            output = chat_pb2.CompletionOutput(finish_reason=sample_pb2.REASON_STOP,
                message=chat_pb2.CompletionMessage(role=chat_pb2.ROLE_ASSISTANT, content="native tool succeeded"))
            if len(requests) == 1:
                output = chat_pb2.CompletionOutput(finish_reason=sample_pb2.REASON_TOOL_CALLS,
                    message=chat_pb2.CompletionMessage(role=chat_pb2.ROLE_ASSISTANT, tool_calls=[
                        chat_pb2.ToolCall(id="tool-1", type=chat_pb2.TOOL_CALL_TYPE_CLIENT_SIDE_TOOL,
                            function=chat_pb2.FunctionCall(name="read_source", arguments='{"path":"source.txt"}'))]))
            return chat_pb2.GetChatCompletionResponse(id="fixture", model="grok-4", outputs=[output],
                usage=usage_pb2.SamplingUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120))

    server = grpc.aio.server()
    chat_pb2_grpc.add_ChatServicer_to_server(Fixture(), server)
    port = server.add_secure_port("localhost:0", grpc.local_server_credentials())
    await server.start()
    try:
        model = {**request(tmp_path, "http://unused").model, "provider": "xai", "model": "grok-4",
                 "provider_options": {"api_host": f"localhost:{port}"}}
        model.pop("base_url")
        job = replace(request(tmp_path, "http://unused"), stage="probe", model=model, max_iterations=3, timeout_seconds=20)
        (job.workspace / "source.txt").write_text("private xAI fixture source")
        if fail:
            with pytest.raises(StoopwatchError) as failure:
                await AgentRunner().run(job)
            assert len(requests) == 1
            assert "private" not in str(failure.value)
        else:
            result = await AgentRunner().run(job)
            assert result.summary == "native tool succeeded"
            assert result.usage == {"model_calls": 2, "tool_calls": 1, "input_tokens": 200, "output_tokens": 40}
            assert len(requests) == 2
    finally:
        await server.stop(None)


async def test_provider_constructor_failure_closes_injected_sdk_client(monkeypatch):
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    closed = []
    original_close = AsyncOpenAI.close

    async def close(self):
        closed.append(True)
        await original_close(self)

    def fail(*args, **kwargs):
        raise ValueError("fixture model failure")

    monkeypatch.setattr(AsyncOpenAI, "close", close)
    monkeypatch.setattr(OpenAIChatModel, "__init__", fail)
    with pytest.raises(ValueError):
        await build_model({"provider": "openai", "model": "fixture", "credentials": {"api_key": "fixture"},
                           "context_window": 128000, "output_limit": 16384})
    assert closed == [True]


@pytest.mark.parametrize("upstream", ["openai", "anthropic", "google", "google-cloud", "groq"])
async def test_gateway_uses_native_upstream_adapter(tmp_path, endpoint, upstream):  # noqa: F811
    url, replies, requests = endpoint
    model = {**request(tmp_path, url).model, "provider": "gateway", "provider_options": {"upstream_provider": upstream}}
    job = replace(request(tmp_path, url), stage="probe", model=model, max_iterations=3, timeout_seconds=20)
    (job.workspace / "source.txt").write_text("gateway fixture source")
    replies.extend((200, body) for body in native_replies("google" if upstream == "google-cloud" else upstream))
    result = await AgentRunner().run(job)
    assert result.summary == "native tool succeeded" and result.usage["tool_calls"] == 1
    assert len(requests) == 2


async def test_mantle_native_responses_model_routes_tool_calls(tmp_path, endpoint):  # noqa: F811
    url, replies, requests = endpoint
    model = {**request(tmp_path, url).model, "provider": "bedrock-mantle", "model": "openai.gpt-oss-20b",
             "api_mode": "responses", "provider_options": {"region_name": "us-east-1"}}
    common = {"id": "resp_fixture", "object": "response", "created_at": 1, "status": "completed", "error": None,
              "incomplete_details": None, "instructions": None, "model": "openai.gpt-oss-20b", "tools": [],
              "parallel_tool_calls": True, "temperature": 1, "tool_choice": "auto", "top_p": 1,
              "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}}
    replies.extend([(200, {**common, "output": [{"type": "function_call", "id": "fc_fixture", "call_id": "tool_fixture",
        "name": "list_source", "arguments": "{}", "status": "completed"}]}),
        (200, {**common, "output": [{"type": "message", "id": "message_fixture", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "native tool succeeded", "annotations": []}]}]})])
    result = await AgentRunner().run(replace(request(tmp_path, url), stage="probe", model=model, max_iterations=3, timeout_seconds=20))
    assert result.summary == "native tool succeeded" and result.usage["tool_calls"] == 1
    assert len(requests) == 2


async def test_gateway_bedrock_uses_native_mapping_and_one_attempt(tmp_path, monkeypatch):
    from botocore.stub import Stubber
    from pydantic_ai import Agent

    from stoopwatch.capabilities.hunch.agent_process import _tools
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "9")
    config = {**request(tmp_path, "https://fixture.invalid").model, "provider": "gateway",
              "provider_options": {"upstream_provider": "bedrock"}}
    model, resources, settings = await build_model(config)
    try:
        assert model.client.meta.config.retries["total_max_attempts"] == 1
        import os
        assert os.environ["AWS_MAX_ATTEMPTS"] == "9"
        stub = Stubber(model.client)
        for body in native_replies("bedrock"):
            stub.add_response("converse", body)
        job = request(tmp_path, "https://fixture.invalid")
        (job.workspace / "source.txt").write_text("gateway fixture source")
        with stub:
            async with Agent(model, tools=_tools(job), model_settings=settings) as agent:
                result = await agent.run("Read source.txt, then confirm success")
            assert result.output == "native tool succeeded"
            assert result.usage.requests == 2 and result.usage.tool_calls == 1
            stub.assert_no_pending_responses()
    finally:
        await resources.close()


async def test_cli_probe_exposes_and_forwards_diagnostic_limits(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from stoopwatch import cli
    captured = {}
    profile = ModelProfile(provider="openai", model="fixture", timeout_seconds=120, max_iterations=6,
        api_key={"kind": "env", "name": "PROBE_FIXTURE_KEY"}, context_window=128000, output_limit=16384)
    settings = SimpleNamespace(profiles={"fixture": profile}, catalog_url="https://unused", catalog_file=None,
                               work_root=tmp_path)
    monkeypatch.setenv("PROBE_FIXTURE_KEY", "fixture-key")

    async def fake_probe(*args, **kwargs):
        captured.update(kwargs)
        return {"status": "passed", "usage": {}}

    monkeypatch.setattr(cli, "probe_model_profile", fake_probe)
    result = await cli.probe_model(settings, None, "fixture")
    assert captured == result["diagnostic_limits"] == {"timeout_seconds": 120, "max_iterations": 6}
    args = cli.parser().parse_args(["probe-model", "--profile", "fixture", "--timeout-seconds", "180", "--max-iterations", "8"])
    result = await cli.operator(args, settings, None)
    assert captured == result["diagnostic_limits"] == {"timeout_seconds": 180, "max_iterations": 8}


@pytest.mark.parametrize("deadline,iterations", [(float("nan"), 3), (float("inf"), 3), (-1, 3), (True, 3), (1, 0), (1, 1.5), (1, True)])
async def test_probe_rejects_invalid_diagnostic_limits_before_any_provider_call(tmp_path, deadline, iterations):
    from stoopwatch.probing import probe_model_profile
    profile = ModelOptions(provider="openai", model="fixture")
    with pytest.raises(StoopwatchError) as failure:
        await probe_model_profile(profile, {}, {}, tmp_path, timeout_seconds=deadline, max_iterations=iterations)
    assert failure.value.kind == "configuration"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("flag,value", [("--timeout-seconds", "nan"), ("--timeout-seconds", "inf"), ("--max-iterations", "-1")])
def test_cli_rejects_invalid_probe_limits_as_usage_errors(flag, value):
    from stoopwatch.cli import parser
    with pytest.raises(SystemExit) as failure:
        parser().parse_args(["probe-model", "--profile", "fixture", flag, value])
    assert failure.value.code == 2
