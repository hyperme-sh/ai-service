"""Buffered streaming completion with authoritative integer usage only."""
import json
import httpx
from controlplane_accounting import Quantity


async def completion(*, base_url, api_key, model, prompt, max_tokens, on_usage=None):
    headers = {'Authorization': f'Bearer {api_key}'} if api_key else {}
    body = dict(model=model, messages=[{'role':'user', 'content':prompt}], max_tokens=max_tokens,
                stream=True, stream_options={'include_usage':True})
    chunks = []
    size = 0
    async with httpx.AsyncClient(timeout=120) as client:
        async with client.stream('POST', base_url.rstrip('/')+'/chat/completions', headers=headers, json=body) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith('data:'): continue
                data = line[5:].strip()
                if data == '[DONE]': break
                event = json.loads(data)
                for choice in event.get('choices', []):
                    content = choice.get('delta', {}).get('content')
                    if content is not None:
                        if not isinstance(content, str): raise ValueError('Invalid model content')
                        chunks.append(content)
                        size += len(content)
                        if size > 8 * 1024 * 1024:
                            raise ValueError("Model output exceeds buffer limit")
                usage = event.get('usage')
                if usage is not None:
                    inp = Quantity(usage['prompt_tokens'], 'tokens').amount
                    out = Quantity(usage['completion_tokens'], 'tokens').amount
                    Quantity(inp + out, 'tokens')
                    # OpenAI usage is a terminal chunk. Returning immediately makes
                    # a subsequent disconnect unable to erase already measured usage.
                    text = ''.join(chunks)
                    if on_usage is not None:
                        await on_usage(text, inp, out)
                    return text, inp, out
    raise ValueError('Model completed without authoritative usage')
