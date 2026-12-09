"""Run the generated consumer against the owning service and migrated Postgres."""

from __future__ import annotations

import asyncio
import importlib
import pkgutil
import socket

import httpx
import pytest
import respx
import uvicorn

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@respx.mock
async def test_generated_inference_and_usage_clients_share_server_contract(
    app, http_client, tenant_headers
):
    # Consume the immutable SDK dependency installed by uv; never a source-tree path.
    sdk = importlib.import_module("openapi_client")
    for module in pkgutil.walk_packages(sdk.__path__, sdk.__name__ + "."):
        importlib.import_module(module.name)
    assert sdk.AiApi is sdk.AIUsageApi
    assert importlib.import_module("openapi_client.api.ai_api").AiApi is sdk.AIUsageApi
    assert importlib.import_module("openapi_client.api.ai0_api").AiApi is sdk.AIUsageApi
    respx.post("http://test-llm.invalid/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "SDK response"}}],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 20,
                    "total_tokens": 30,
                },
            },
        )
    )
    # http_client owns the application's lifespan/auth fixtures. Uvicorn serves the
    # same real app on its event loop; only upstream inference/authorization are fixtures.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise AssertionError(
                            "SDK fixture server exited before readiness"
                        )
                    await asyncio.sleep(0.01)

            def consume():
                with sdk.ApiClient(
                    sdk.Configuration(host=f"http://127.0.0.1:{port}")
                ) as client:
                    client.default_headers.update(tenant_headers)
                    result = sdk.AIApi(client).inference_api_v1_ai_inference_post(
                        sdk.InferenceRequest(
                            prompt="ping",
                            model="sdk-contract-test",
                            billing_mode="none",
                        ),
                        _request_timeout=5,
                    )
                    assert result.text == "SDK response"
                    usage = sdk.AIUsageApi(client)
                    history = usage.api_v1_ai_usage_history_get(_request_timeout=5)
                    summary = sdk.AiApi(client).api_v1_ai_usage_summary_get(
                        _request_timeout=5
                    )
                    assert any(item.id == result.inference_id for item in history.items)
                    assert summary.total_input_tokens >= 10
                    assert summary.total_output_tokens >= 20

            await asyncio.to_thread(consume)
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)
