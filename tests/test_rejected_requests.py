"""A request the model service refuses must not break the chat after it (2026-12-12).

On 12-11 the relay refused one request in a private chat with a bare 400. The reason was thrown
away, the request was sent again without tools, and the refused message stayed in every later
prompt: the chat failed for twelve hours, a plain "栗子" included. Local fakes only.
"""
import asyncio
import json

import httpx
import pytest

from shiori.chat import ChatService
from shiori.db import REJECTED_EVENT, Store
from shiori.onebot import OneBotBridge
from shiori.provider import (Provider, ProviderContentFilterError, ProviderError, ProviderOutputBudgetError,
                             ProviderRateLimitError, content_refusal, upstream_detail)
from shiori.settings import Settings
from shiori.social import WITHDRAW_MAX, _failure_feedback, rejected_request, withdraw_rejected

PRIVATE = 'qq:private:101'
GROUP = 'qq:group:202'
BLOCKED = {'error': {'code': 400, 'status': 'PROHIBITED_CONTENT', 'message': '请求内容存在违规，已拦截'}}


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
def provider(tmp_path, monkeypatch):
    store, settings = Store(tmp_path), Settings(tmp_path)
    settings.update({'model': {'base_url': 'https://fixture.invalid/v1', 'model': 'fixture', 'api_key': 'fixture-key-not-real'}})
    seen, answers = [], []
    original = httpx.AsyncClient

    def handler(request):
        seen.append(json.loads(request.content))
        status, body = answers.pop(0) if len(answers) > 1 else answers[0]
        return httpx.Response(status, json=body) if not isinstance(body, str) else httpx.Response(status, text=body)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda *a, **kw: original(*a, transport=httpx.MockTransport(handler), **kw))
    yield Provider(settings, store), store, seen, answers
    store.close()


def complete(model, **kwargs):
    return asyncio.run(model.complete([{'role': 'user', 'content': '你好'}], purpose='chat', **kwargs))


def test_a_content_block_is_named_and_not_sent_again_without_tools(provider):
    model, store, seen, answers = provider
    answers.append((400, BLOCKED))
    with pytest.raises(ProviderContentFilterError) as caught:
        complete(model, tools=[{'type': 'function', 'function': {'name': 'x'}}])
    assert len(seen) == 1                                   # no second try without tools
    assert caught.value.status_code == 400 and 'PROHIBITED_CONTENT' in caught.value.upstream_message
    assert not any(event['kind'] == 'model' and '工具' in event['message'] for event in store.list_events())


def test_an_unexplained_400_keeps_the_tool_retry_and_its_reason(provider):
    model, store, seen, answers = provider
    answers.append((400, {'error': {'message': 'Invalid request: bad field, key=fixture-key-not-real'}}))
    with pytest.raises(ProviderError) as caught:
        complete(model, tools=[{'type': 'function', 'function': {'name': 'x'}}])
    assert len(seen) == 2 and 'tools' not in seen[1]
    error = caught.value
    assert not isinstance(error, ProviderContentFilterError) and error.status_code == 400
    assert 'bad field' in error.upstream_message and 'fixture-key-not-real' not in error.upstream_message
    # The local log keeps the reason; the chat notice never does.
    store.exception_redactor = lambda text: str(text).replace('fixture-key-not-real', '[已隐藏]')
    store.add_exception('social_error', '群聊回复未完成，请检查模型与连接', error, scope_id=PRIVATE)
    event = next(e for e in store.list_events() if e['kind'] == 'social_error')
    assert event['details']['status'] == 400 and 'bad field' in event['details']['upstream']
    assert 'bad field' not in _failure_feedback(error)


def test_a_403_is_only_a_content_block_when_it_says_so(provider):
    model, store, seen, answers = provider
    answers.append((403, {'error': {'message': 'model not allowed for this token'}}))
    with pytest.raises(ProviderError) as caught:
        complete(model)
    assert not isinstance(caught.value, ProviderContentFilterError) and caught.value.status_code == 403
    assert rejected_request(caught.value) == ''


def test_upstream_detail_reads_common_shapes():
    class Response:
        def __init__(self, text):
            self.text = text
    assert upstream_detail(Response(json.dumps(BLOCKED, ensure_ascii=False))) == 'PROHIBITED_CONTENT 400 请求内容存在违规，已拦截'
    assert upstream_detail(Response('{"error": "tools unsupported"}')) == 'tools unsupported'
    assert upstream_detail(Response('<html> gateway   error </html>')) == '<html> gateway error </html>'
    assert 'sk-' not in upstream_detail(Response('{"message": "bad key sk-abcdefghijklmnop"}'))
    assert content_refusal('SAFETY') and content_refusal('内容存在违规') and not content_refusal('tools unsupported')


def test_which_failures_withdraw_messages():
    def with_status(error, status):
        error.status_code = status
        return error
    assert rejected_request(ProviderContentFilterError()) == 'content_filter'
    assert rejected_request(with_status(ProviderError('x'), 400)) == 'rejected'
    assert rejected_request(with_status(ProviderError('x'), 422)) == 'rejected'
    for kept in (with_status(ProviderError('x'), 401), with_status(ProviderError('x'), 403),
                 with_status(ProviderRateLimitError('x'), 429), with_status(ProviderOutputBudgetError(), 400),
                 ProviderError('no status'), ValueError('x')):
        assert rejected_request(kept) == ''
    assert '不会再带进对话' in _failure_feedback(ProviderContentFilterError())
    assert '不会再带进对话' not in _failure_feedback(ProviderContentFilterError(), planner=True)


def say(store, scope, user, text):
    return store.add_message(scope, str(user), 'user', text)


def test_withdrawn_messages_leave_history_and_take_earlier_unanswered_lines(tmp_path):
    store = Store(tmp_path)
    try:
        say(store, PRIVATE, 101, '早上好')
        store.add_message(PRIVATE, 'assistant', 'assistant', '早呀')
        refused = [say(store, PRIVATE, 101, f'被拒的第{i}句') for i in range(3)]
        store.add_message(PRIVATE, 'assistant', 'assistant', '这次回复没能完成', failure_feedback=True)
        current = say(store, PRIVATE, 101, '栗子')
        before = store.blocked_memory_sources(PRIVATE)        # warm the cache: the new event must still show
        withdrawn = withdraw_rejected(store, PRIVATE, [{'message': current}], ProviderContentFilterError())
        assert withdrawn == [item['id'] for item in refused] + [current['id']]
        assert store.blocked_memory_sources(PRIVATE) == before | set(withdrawn)
        event = next(e for e in store.list_events() if e['kind'] == REJECTED_EVENT)
        assert event['details']['reason'] == 'content_filter' and event['details']['earlier'] == 3
        # A failure that is not a refusal withdraws nothing.
        assert withdraw_rejected(store, PRIVATE, [{'message': say(store, PRIVATE, 101, '还在吗')}], ProviderError('超时')) == []
    finally:
        store.close()


def test_in_a_group_only_the_same_people_and_at_most_twenty(tmp_path):
    store = Store(tmp_path)
    try:
        store.add_message(GROUP, 'assistant', 'assistant', '大家好')
        mine = [say(store, GROUP, 101, f'第{i}句') for i in range(WITHDRAW_MAX + 5)]
        other = say(store, GROUP, 102, '路过')
        current = say(store, GROUP, 101, '在吗')
        error = ProviderError('模型服务返回 400：服务请求失败。')
        error.status_code = 400
        withdrawn = withdraw_rejected(store, GROUP, [{'message': current}], error)
        assert other['id'] not in withdrawn and len(withdrawn) == WITHDRAW_MAX + 1
        assert withdrawn[-1] == current['id'] and withdrawn[0] == mine[-WITHDRAW_MAX]['id']
    finally:
        store.close()


@pytest.mark.anyio
async def test_after_a_refusal_the_next_message_is_answered_without_it(tmp_path):
    settings, store = Settings(tmp_path), Store(tmp_path)
    settings.update({'model': {'base_url': 'https://fixture.invalid/v1', 'model': 'fixture'},
                     'onebot': {'enabled': True, 'chat_policy': 'blacklist', 'access_token': 'fixture-onebot-token'},
                     'debounce': {'enabled': False}, 'stickers': {'enabled': False}, 'memory': {'organization_enabled': False}})
    store.upsert_scope({'id': PRIVATE, 'auto_memory': False, 'plan_enabled': False, 'merge_window_ms': 0})
    calls, sent = [], []

    class Model:
        async def complete(self, messages, **kwargs):
            if kwargs.get('purpose', 'chat') != 'chat':
                return {'content': '', 'message': {'role': 'assistant', 'content': ''}, 'tool_calls': [], 'usage': {}}
            calls.append(json.dumps(messages, ensure_ascii=False))
            if '不该说的话' in calls[-1]:
                raise ProviderContentFilterError()
            return {'content': '嗯嗯', 'message': {'role': 'assistant', 'content': '嗯嗯'}, 'tool_calls': [], 'usage': {}}
    chat = ChatService(store, settings, Model())
    bridge = OneBotBridge(store, settings, chat)
    bridge._self_id = '999'

    async def send(scope, text, **kwargs):
        sent.append(text)
        return True
    bridge.send = send

    async def message(identifier, text):
        await bridge.handle_event({'post_type': 'message', 'message_type': 'private', 'self_id': 999, 'user_id': 101,
                                   'message_id': identifier, 'message': [{'type': 'text', 'data': {'text': text}}]})
        for task in list(bridge._events):
            await asyncio.wait_for(task, 10)
    try:
        await message(1, '不该说的话')
        await asyncio.sleep(0)
        await message(2, '栗子')
    finally:
        await bridge.stop()
        await chat.close()
    try:
        assert len(calls) == 2 and '栗子' in calls[1] and '不该说的话' not in calls[1]
        assert any('内容过滤' in text for text in sent) and sent[-1] == '嗯嗯'
        assert [e['details']['reason'] for e in store.list_events() if e['kind'] == REJECTED_EVENT] == ['content_filter']
    finally:
        store.close()


@pytest.mark.parametrize('purpose,fallback,expected', [
    ('chat', True, 20), ('image_caption', True, 90), ('image_caption', False, 20), ('chat', False, 20)])
def test_a_short_first_token_wait_is_kept_for_tasks_that_can_move_to_the_backup(tmp_path, monkeypatch, purpose, fallback, expected):
    # 12-12: the chat model is also the image caption model; captions cannot move to the backup,
    # so a 20 s first-token wait meant for replies must not cut them off.
    store, settings = Store(tmp_path), Settings(tmp_path)
    settings.update({'model': {'base_url': 'https://fixture.invalid/v1', 'model': 'fixture', 'stream_mode': 'on',
                               'first_token_timeout_seconds': 20, 'timeout_fallback': fallback}})
    seen = []

    async def receive(client, url, payload, headers, *, first_token_seconds, **kwargs):
        seen.append(first_token_seconds)
        body = {'choices': [{'message': {'role': 'assistant', 'content': '好'}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 5, 'completion_tokens': 1}}
        return httpx.Response(200, json=body, request=httpx.Request('POST', url)), None
    monkeypatch.setattr('shiori.provider.receive_chat', receive)
    try:
        asyncio.run(Provider(settings, store).complete([{'role': 'user', 'content': '你好'}], purpose=purpose))
    finally:
        store.close()
    assert seen == [expected]
