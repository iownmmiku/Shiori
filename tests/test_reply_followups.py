"""A person adds a line while she is about to answer: one reply to all of it, not two.

On the server 80 of 1320 replies in two weeks were followed by a second one
for a line the same person had added meanwhile, most of them before she had
written a word. All transports and models here are local fixtures.
"""
import asyncio
import json

import httpx
import pytest

from shiori import reply_turn
from shiori.chat import ChatService
from shiori.db import Store
from shiori.onebot import OneBotBridge
from shiori.provider import Provider
from shiori.settings import Settings
from test_message_debounce import drain, send, setup  # noqa: F401  (fixture)

GROUP = 'qq:group:202'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def hold(chat, *, phase=None):
    """The first reply waits in the model request; `phase` says what it has done by then."""
    chat.blocker, chat.begun, plain = asyncio.Event(), False, chat.respond

    async def respond(*args, **kwargs):
        if phase and not chat.calls:
            phase()
        return await plain(*args, **kwargs)
    chat.respond = respond


def events(store, kind):
    return [item['details'] for item in store.list_events(limit=200) if item['kind'] == kind]


@pytest.mark.anyio
@pytest.mark.parametrize('scope', [GROUP, 'qq:private:303'])
async def test_a_line_added_before_the_first_word_is_answered_together(setup, scope):
    store, _, chat, flow, sent, _ = setup
    store.upsert_scope({'id': scope, 'plan_enabled': False, 'auto_memory': False})
    hold(chat)
    try:
        await send(flow, '帮我看看这个', scope=scope)
        await asyncio.wait_for(chat.entered.wait(), 30)
        result = await send(flow, '就是刚才那张表', scope=scope)
        assert result == {'accepted': True, 'code': 'joined_reply'}
        await asyncio.sleep(.05)
        await send(flow, '第三行', scope=scope)          # joins the same wait
        await drain(flow)
        assert [call[2] for call in chat.calls] == ['帮我看看这个', '帮我看看这个\n就是刚才那张表\n第三行']
        assert [text for _, text, _ in sent] == ['帮我看看这个\n就是刚才那张表\n第三行']
        metadata = chat.calls[1][4]
        assert metadata['existing_message_id'] == metadata['source_ids'][-1] and len(metadata['merged_message_ids']) == 3
        assert metadata['flow_trace_id'] == chat.calls[0][4]['flow_trace_id']
        # The dropped try left no reply behind.
        assert len([m for m in store.list_messages(scope) if m['role'] == 'assistant']) == 1
        [event] = events(store, 'qq_followup')
        assert event['input_count'] == 3 and event['joined'] == 2 and event['rewritten'] is True
        assert not flow._writing and not flow._debounce_windows
    finally:
        chat.blocker.set()
        await flow.close()


@pytest.mark.anyio
@pytest.mark.parametrize('phase', [reply_turn.reply_begun, reply_turn.reply_acted])
async def test_after_the_first_word_or_a_tool_it_gets_its_own_reply(setup, phase):
    _, _, chat, flow, sent, _ = setup
    hold(chat, phase=phase)
    try:
        await send(flow, '第一句')
        await asyncio.wait_for(chat.entered.wait(), 30)
        assert (await send(flow, '补充'))['code'] == 'debounce_buffered'
        chat.blocker.set()
        await drain(flow)
        assert [text for _, text, _ in sent] == ['第一句', '补充']
    finally:
        chat.blocker.set()
        await flow.close()


@pytest.mark.anyio
@pytest.mark.parametrize('line', [
    {'user': '404', 'text': '我也想问'},
    {'text': '/status'},
    {'text': '不对，我是想问另一个问题'},
    {'text': '你看呢', 'metadata': {'mentioned_user_ids': ['404']}},
    {'text': '你看呢', 'metadata': {'reply_to_id': '77', 'reply_to_bot': False}}])
async def test_only_what_the_same_person_adds_to_her_joins(setup, line):
    _, _, chat, flow, _, _ = setup
    hold(chat)
    try:
        await send(flow, '第一句')
        await asyncio.wait_for(chat.entered.wait(), 30)
        user = line.get('user', '303')
        result = await flow.handle(GROUP, user, line['text'], [], {
            'at_bot': True, 'trusted_identity': {'account_id': user}, **line.get('metadata', {})}, direct=True, wait=False)
        assert result['code'] == 'debounce_buffered' and not events(flow.store, 'qq_followup')
    finally:
        chat.blocker.set()
        await flow.close()


@pytest.mark.anyio
async def test_it_is_rewritten_once_and_can_be_switched_off(setup):
    _, config, chat, flow, sent, _ = setup
    chat.gates, plain = [asyncio.Event(), asyncio.Event()], chat.respond

    async def respond(scope_id, user_id, text, images=None, metadata=None):
        gate = chat.gates[len(chat.calls)] if len(chat.calls) < 2 else None
        result = None
        if gate:
            chat.calls.append((scope_id, user_id, text))
            await gate.wait()
            chat.calls.pop()
        result = await plain(scope_id, user_id, text, images=images, metadata=metadata)
        return result
    chat.respond = respond
    try:
        await send(flow, '一')
        while not chat.calls:
            await asyncio.sleep(.01)
        assert (await send(flow, '二'))['code'] == 'joined_reply'
        while len(chat.calls) < 2:
            await asyncio.sleep(.01)
        assert (await send(flow, '三'))['code'] == 'debounce_buffered'     # the second try is let through
        for gate in chat.gates:
            gate.set()
        await drain(flow)
        assert [text for _, text, _ in sent] == ['一\n二', '三']
        config.config['debounce']['merge_followups'] = False
        hold(chat)
        chat.calls.clear()
        chat.entered.clear()
        await send(flow, '四')
        while not chat.calls:
            await asyncio.sleep(.01)
        assert (await send(flow, '五'))['code'] == 'debounce_buffered'
    finally:
        chat.blocker.set()
        for gate in chat.gates:
            gate.set()
        await flow.close()


@pytest.mark.anyio
async def test_lines_that_arrive_while_the_planner_decides_join_without_a_rewrite(setup):
    store, config, chat, flow, sent, _ = setup
    store.upsert_scope({'id': GROUP, 'plan_enabled': True, 'proactive_reply': True, 'trigger_at': False})
    deciding, decide, plain = asyncio.Event(), asyncio.Event(), chat.provider.complete

    async def complete(messages, **kwargs):
        deciding.set()
        await decide.wait()
        return await plain(messages, **kwargs)
    chat.provider.complete = complete
    try:
        await send(flow, '有人知道怎么弄吗', direct=False)
        await asyncio.wait_for(deciding.wait(), 30)
        assert (await send(flow, '急用', direct=False))['code'] == 'debounce_buffered'
        await send(flow, '我也想知道', user='404', direct=False)
        decide.set()
        await drain(flow)
        assert chat.calls[0][2] == '有人知道怎么弄吗\n急用'
        assert all('急用' not in call[2] for call in chat.calls[1:])
        assert len(chat.calls[0][4]['source_ids']) == 2
        [event] = events(store, 'qq_followup')
        assert event['rewritten'] is False
    finally:
        decide.set()
        await flow.close()


@pytest.mark.anyio
async def test_closing_during_a_rewrite_leaves_nothing_running(setup):
    _, _, chat, flow, sent, _ = setup
    hold(chat)
    await send(flow, '第一句')
    await asyncio.wait_for(chat.entered.wait(), 30)
    await send(flow, '补充')
    await flow.close()
    assert not sent and not flow._writing
    assert not [task for task in asyncio.all_tasks() if 'ConversationFlow' in repr(task.get_coro()) and not task.done()]


class Stream(httpx.AsyncByteStream):
    """Server-sent chunks that wait for `gates[n]` before chunk n."""

    def __init__(self, words, gates=()):
        self.words, self.gates = words, dict(gates)

    async def __aiter__(self):
        for number, word in enumerate(self.words):
            if number in self.gates:
                await self.gates[number].wait()
            last = number == len(self.words) - 1
            yield ('data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': word},
                   'finish_reason': 'stop' if last else None}]}, ensure_ascii=False) + '\n\n').encode()
        yield b'data: [DONE]\n\n'


@pytest.mark.anyio
@pytest.mark.parametrize('written', [False, True])
async def test_with_the_real_chat_service_and_a_streamed_reply(tmp_path, monkeypatch, written):
    """The follow-up comes before the first streamed word, or after it."""
    settings, store = Settings(tmp_path), Store(tmp_path)
    settings.update({'model': {'base_url': 'https://fixture.invalid/v1', 'model': 'fixture', 'api_key': 'fixture-key'},
        'onebot': {'enabled': True, 'chat_policy': 'blacklist', 'access_token': 'fixture-onebot-token'},
        'debounce': {'enabled': True, 'seconds': .2, 'max_wait_seconds': 2}, 'stickers': {'enabled': False},
        'output': {'enabled': False}, 'memory': {'organization_enabled': False}})
    store.upsert_scope({'id': GROUP, 'auto_memory': False, 'plan_enabled': False})
    gate, requests, sent = asyncio.Event(), [], []

    async def handler(request):
        body = json.loads(request.content)
        assert body['stream'] is True
        requests.append(json.dumps(body['messages'][-1], ensure_ascii=False))
        first = len(requests) == 1
        return httpx.Response(200, headers={'content-type': 'text/event-stream'},
            stream=Stream(['第一', '次回答'], {int(written): gate}) if first else Stream(['合在一起', '的回答']))
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
    chat = ChatService(store, settings, Provider(settings, store))
    bridge = OneBotBridge(store, settings, chat)
    bridge._self_id = '999'

    async def deliver(scope, text, **kwargs):
        sent.append(text)
        return True
    bridge.send = deliver

    async def say(identifier, text):
        await bridge.handle_event({'post_type': 'message', 'message_type': 'group', 'group_id': 202, 'self_id': 999,
            'user_id': 101, 'message_id': identifier, 'sender': {'card': '小明'},
            'message': [{'type': 'at', 'data': {'qq': '999'}}, {'type': 'text', 'data': {'text': text}}]}, wait=False)
    try:
        await say(1, '帮我看看这个')
        while not requests:
            await asyncio.sleep(.01)
        await asyncio.sleep(.1)                    # the first chunk, when it is let through, has been read
        await say(2, '就是昨天那张')
        await asyncio.sleep(.05)
        gate.set()
        for _ in range(1500):
            if not bridge._flow._jobs and not bridge._flow._debounce_windows:
                break
            await asyncio.sleep(.02)
        replies = [item for item in store.list_messages(GROUP) if item['role'] == 'assistant']
        assert len(requests) == 2 and '就是昨天那张' in requests[1]
        if written:
            assert sent == ['第一次回答', '合在一起的回答'] and len(replies) == 2
        else:
            assert sent == ['合在一起的回答'] and len(replies) == 1 and '帮我看看这个' in requests[1]
            assert len(replies[0]['metadata']['source_ids']) == 2
        assert len(store.list_messages(GROUP)) == 2 + len(replies)
        assert not [item for item in store.list_events(limit=200) if 'error' in item['kind'] or item['kind'] == 'qq_suppressed']
        assert not chat._active
    finally:
        gate.set()
        await bridge.stop()
        await chat.close()
        store.close()


def test_outside_a_reply_the_signals_do_nothing():
    reply_turn.reply_begun()
    reply_turn.reply_acted()
    turn = reply_turn.ReplyTurn()
    with reply_turn.writing(turn):
        reply_turn.reply_begun()
        reply_turn.reply_acted()
        reply_turn.reply_acted(False)
    reply_turn.reply_acted()
    assert turn.begun and not turn.acted
