"""A service that puts an error object into the stream (model_stream.UpstreamStreamError): its own words are
kept, and when no answer text has arrived yet another model may answer. The relay on the server sends
{"error": {"code": 400, "status": "EMPTY_MODEL_OUTPUT", ...}} when a thinking model uses up the output
allowance; 14 replies failed that way in two days as "模型流返回无效事件"."""
import asyncio
import json

import httpx
import pytest

from shiori.db import Store
from shiori.model_stream import UpstreamStreamError, receive_chat
from shiori.provider import Provider, ProviderError, ProviderOutputBudgetError
from shiori.settings import PROVIDER_DEFAULTS, Settings


class Chunks(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts

    async def __aiter__(self):
        for part in self.parts:
            yield part


def sse(item):
    return ('data: ' + json.dumps(item, ensure_ascii=False) + '\n\n').encode()


def delta(**fields):
    return sse({'choices': [{'index': 0, 'delta': fields, 'finish_reason': None}]})


EMPTY = sse({'error': {'code': 400, 'status': 'EMPTY_MODEL_OUTPUT',
                       'message': '正文输出为空（因思考内容中存在违规内容），请立即降低思考强度'}})
QUOTA = sse({'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED', 'message': 'quota   exhausted for this minute'}})


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store, settings = Store(tmp_path), Settings(tmp_path)
    settings.update({'providers': [dict(PROVIDER_DEFAULTS, id=key, model=key, base_url=f'https://{key}.invalid/v1') for key in ('a', 'b')],
                     'routing': {'chat': 'a', 'fallback': ['b']}})
    original = httpx.AsyncClient
    seen = []

    def serve(first):
        def handler(request):
            seen.append(request.url.host)
            if request.url.host == 'a.invalid':
                return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Chunks(first))
            return httpx.Response(200, json={'choices': [{'message': {'content': '备用模型的回答'}}]})
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    yield Provider(settings, store), settings, store, serve, seen
    store.close()


def test_the_stream_reader_keeps_the_services_words():
    async def scenario(parts):
        stream = Chunks(parts)
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=stream))) as client:
            await receive_chat(client, 'https://x.invalid/v1/chat/completions', {'stream': True}, {})
    with pytest.raises(UpstreamStreamError) as caught:
        asyncio.run(scenario([delta(reasoning_content='想了很久'), EMPTY]))
    error = caught.value
    assert (error.code, error.status, error.produced, error.empty_output) == (400, 'EMPTY_MODEL_OUTPUT', False, True)
    assert '正文输出为空' in str(error) and '无效事件' not in str(error)
    with pytest.raises(UpstreamStreamError) as caught:
        asyncio.run(scenario([delta(content='写到一半'), QUOTA]))
    assert caught.value.produced and not caught.value.empty_output
    assert caught.value.detail == 'quota exhausted for this minute'


def test_an_empty_answer_counts_as_a_used_up_allowance_and_the_backup_answers(setup):
    provider, _, store, serve, seen = setup
    serve([delta(reasoning_content='想了很久'), EMPTY])
    assert asyncio.run(provider.complete([{'role': 'user', 'content': '在吗'}]))['content'] == '备用模型的回答'
    assert seen == ['a.invalid', 'b.invalid']
    event = next(item for item in store.list_events(20) if item['kind'] == 'model_output_budget')
    assert event['details']['upstream_status'] == 'EMPTY_MODEL_OUTPUT' and event['details']['purpose'] == 'chat'


def test_another_error_before_any_text_also_goes_to_the_backup(setup):
    provider, settings, _, serve, seen = setup
    serve([QUOTA])
    assert asyncio.run(provider.complete([{'role': 'user', 'content': '在吗'}]))['content'] == '备用模型的回答'
    assert seen == ['a.invalid', 'b.invalid']
    # Without a backup the reply fails with the service's own words, not "invalid event".
    settings.update({'routing': {'fallback': []}})
    seen.clear()
    provider._health.clear()
    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.complete([{'role': 'user', 'content': '在吗'}]))
    assert 'RESOURCE_EXHAUSTED' in str(caught.value) and 'quota exhausted' in str(caught.value)
    assert '无效事件' not in str(caught.value) and getattr(caught.value, 'status_code', None) == 429


def test_an_error_after_text_started_is_not_answered_again_elsewhere(setup):
    provider, _, _, serve, seen = setup
    serve([delta(content='写到一半'), QUOTA])
    with pytest.raises(ProviderError) as caught:
        asyncio.run(provider.complete([{'role': 'user', 'content': '在吗'}]))
    assert not caught.value.retryable and not isinstance(caught.value, ProviderOutputBudgetError)
    assert seen == ['a.invalid'] and 'quota exhausted' in str(caught.value)


def test_after_a_tool_ran_nothing_is_replayed(setup):
    provider, _, _, serve, seen = setup
    serve([delta(reasoning_content='想了很久'), EMPTY])
    messages = [{'role': 'user', 'content': '查一下'}, {'role': 'tool', 'tool_call_id': 'c1', 'content': '已经执行'}]
    with pytest.raises(ProviderOutputBudgetError) as caught:
        asyncio.run(provider.complete(messages))
    assert not caught.value.retryable and seen == ['a.invalid']
