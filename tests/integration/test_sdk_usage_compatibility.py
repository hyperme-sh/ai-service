"""Run the generated consumer against the owning service and a fake Plane."""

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
    import json
    import uuid
    tenant = tenant_headers["X-Tenant-ID"]
    base = f"http://plane.invalid/api/v1/hypermesh/internal/ai/{tenant}/"
    rows = []
    measured = {}

    def accounting(request):
        action = json.loads(request.content)
        actor, key = request.url.path.split("/")[-2:]
        if action["action"] == "read":
            return httpx.Response(404, json={"detail": "not_found"})
        if action["action"] == "measured":
            measured.update(action)
            measured.setdefault("outcome", "complete")
        if action["action"] == "finish":
            rows.append(dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"ai:{tenant}:{actor}:{key}")),
                             user_id=actor, model="sdk-contract-test", created_at="2026-01-01T00:00:00Z",
                             input_tokens=measured["input_tokens"], output_tokens=measured["output_tokens"]))
            return httpx.Response(200, json=dict(result=measured, accounting_ref="fixture"))
        return httpx.Response(200, json=dict(stage="reserved" if action["action"] == "prepare" else "running"))

    respx.route(method="POST", url__startswith=base + "accounting-requests/").mock(side_effect=accounting)
    respx.get(base + "outbox").respond(200, json={"items": []})
    respx.get(base + "usage/history").mock(side_effect=lambda request: httpx.Response(200, json={"items": rows, "total": len(rows)}))
    respx.get(base + "usage/summary").respond(200, json={"input_tokens": 10, "output_tokens": 20})
    respx.post("http://test-llm.invalid/v1/chat/completions").respond(
        200, text='data: {"choices":[{"delta":{"content":"SDK response"}}],"usage":{"prompt_tokens":10,"completion_tokens":20}}\n\ndata: [DONE]\n')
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
