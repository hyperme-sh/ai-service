import asyncio
import httpx
import pytest
from ai_service.infrastructure.metered_llm import completion


@pytest.mark.asyncio
async def test_stream_partial_output_uses_terminal_usage(respx_mock):
    respx_mock.post('https://model.invalid/chat/completions').mock(return_value=httpx.Response(200,
        text='data: {"choices":[{"delta":{"content":"partial"}}]}\n\ndata: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":3}}\n\ndata: [DONE]\n'))
    assert await completion(base_url='https://model.invalid',api_key='',model='a',prompt='hello',max_tokens=10) == ('partial',2,3)


@pytest.mark.asyncio
async def test_stream_without_usage_does_not_guess_or_release(respx_mock):
    respx_mock.post('https://model.invalid/chat/completions').mock(return_value=httpx.Response(200,
        text='data: {"choices":[{"delta":{"content":"partial"}}]}\n\ndata: [DONE]\n'))
    with pytest.raises(ValueError, match='authoritative'):
        await completion(base_url='https://model.invalid',api_key='',model='a',prompt='hello',max_tokens=10)


@pytest.mark.asyncio
async def test_cancelled_stream_preserves_unknown_outcome(respx_mock):
    class CancelledStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            raise asyncio.CancelledError()
    respx_mock.post('https://model.invalid/chat/completions').mock(return_value=httpx.Response(200,stream=CancelledStream()))
    with pytest.raises(asyncio.CancelledError):
        await completion(base_url='https://model.invalid',api_key='',model='a',prompt='hello',max_tokens=10)


@pytest.mark.asyncio
async def test_terminal_usage_is_persisted_before_stream_cleanup(respx_mock):
    calls = []
    async def measured(text, inp, out): calls.append((text, inp, out))
    respx_mock.post('https://model.invalid/chat/completions').mock(return_value=httpx.Response(200,
        text='data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":0}}\n\n'))
    await completion(base_url='https://model.invalid',api_key='',model='a',prompt='hello',max_tokens=10,on_usage=measured)
    assert calls == [('', 2, 0)]
