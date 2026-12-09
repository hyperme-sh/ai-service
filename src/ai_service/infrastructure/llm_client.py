"""OpenAI-compatible chat completions over HTTP."""

from __future__ import annotations

import httpx


async def chat_completion(
    *,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    max_tokens: int,
) -> tuple[str, int, int]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }
    async with httpx.AsyncClient() as client:
        r = await client.post(url, json=body, headers=headers, timeout=120.0)
        r.raise_for_status()
        data = r.json()
    text = str(data["choices"][0]["message"]["content"])
    usage = data.get("usage") or {}
    inp = int(usage.get("prompt_tokens") or max(1, len(prompt) // 4))
    out = int(usage.get("completion_tokens") or max(1, len(text) // 4))
    return text, inp, out
