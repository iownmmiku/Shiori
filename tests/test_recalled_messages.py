"""A message taken back in QQ is not answered, quoted back, or kept as something she knows.

In one week members of the recorded chats took back 101 messages and nothing
noticed. All transports and models here are local fixtures.
"""
import asyncio
import json

import pytest

from shiori.chat_workspace import ChatWorkspace
from shiori.conversation_history import RECALLED_QUOTE
from shiori.db import Store
from shiori.runtime_logs import summary
from test_message_debounce import drain, send, setup  # noqa: F401  (fixture)
from test_quotes_and_forwards import SCOPE, Connector, at_bot, event, finish, last_request, runtime  # noqa: F401

GROUP = 'qq:group:202'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def text(value):
    return [{'type': 'text', 'data': {'text': value}}]


def recall(identifier, *, user=101, operator=None, **over):
    return {'post_type': 'notice', 'notice_type': 'group_recall', 'group_id': 202, 'self_id': 999, 'user_id': user,
            'operator_id': operator or user, 'message_id': identifier, **over}


def events(store, kind):
    return [item['details'] for item in store.list_events(limit=200) if item['kind'] == kind]


def stored(store, content, scope=GROUP):
    return next(m for m in store.list_messages(scope) if m['content'] == content)


# --- the notice ---------------------------------------------------------------------------------

@pytest.mark.anyio
async def test_a_recalled_message_leaves_later_prompts_and_its_quotes(runtime):
    store, chat, bridge, calls = runtime
    bridge._socket = connector = Connector(bridge, {'get_msg': {'message': '密码是芝麻开门'}})
    try:
        await bridge.handle_event(event(11, text('密码是芝麻开门')))
        await bridge.handle_event(event(12, text('今天好热')))
        await bridge.handle_event(recall(11))
        await bridge.handle_event(recall(11))                       # sent twice, recorded once
        await bridge.handle_event(event(13, at_bot('你看到什么了', reply=11), user=102, name='小红'))
    finally:
        await finish(chat, bridge)
    prompt = json.dumps(calls[-1], ensure_ascii=False)
    assert '芝麻开门' not in prompt and '今天好热' in prompt
    assert RECALLED_QUOTE in last_request(calls)[0]
    assert not [action for action in connector.actions if action['action'] == 'get_msg']
    [found] = events(store, 'message_recalled')
    assert found['source_ids'] == [stored(store, '密码是芝麻开门')['id']] and found['by_other'] is False
    assert stored(store, '密码是芝麻开门')                            # kept on this machine, marked in the console
    marked = {item['content']: item.get('recalled') for item in ChatWorkspace(store).qq_messages(SCOPE)['items']}
    assert marked['密码是芝麻开门'] is True and marked['今天好热'] is None


@pytest.mark.anyio
async def test_recalls_that_concern_nothing_stored_are_ignored(runtime):
    store, chat, bridge, _ = runtime
    try:
        await bridge.handle_event(event(21, text('在吗')))
        for notice in (recall(21, user=999), recall(''), recall(77), recall(21, group_id='x'),
                       recall(21, group_id=303), recall(21, notice_type='friend_recall')):
            await bridge.handle_event(notice)
        assert not events(store, 'message_recalled')
        await bridge.handle_event(recall(21, operator=555))
        assert events(store, 'message_recalled')[0]['by_other'] is True
        assert '由别人撤回' in summary('message_recalled', events(store, 'message_recalled')[0])
    finally:
        await finish(chat, bridge)


@pytest.mark.anyio
async def test_taken_back_while_its_quote_was_being_fetched(runtime):
    store, chat, bridge, calls = runtime

    class Slow(Connector):
        async def send_json(self, action):
            await bridge.handle_event(recall(31))
            await super().send_json(action)
    bridge._socket = Slow(bridge, {'get_msg': {'message': '原话'}})
    try:
        await bridge.handle_event(event(31, at_bot('你怎么看', reply=5001)))
    finally:
        await finish(chat, bridge)
    assert not calls and not store.list_messages(SCOPE)


@pytest.mark.anyio
async def test_a_recall_in_the_middle_of_her_reply_stops_it(runtime):
    store, chat, bridge, calls = runtime
    sent, asked, plain = [], asyncio.Event(), chat.provider.complete

    async def complete(messages, **kwargs):
        if kwargs.get('purpose', 'chat') == 'chat':
            asked.set()
            await asyncio.sleep(.2)
        return await plain(messages, **kwargs)
    chat.provider.complete = complete

    async def deliver(scope, text, **kwargs):
        sent.append(text)
        return True
    bridge.send = deliver
    try:
        await bridge.handle_event(event(41, at_bot('帮我看看')), wait=False)
        await asyncio.wait_for(asked.wait(), 30)
        await bridge.handle_event(recall(41))
        while not events(store, 'qq_suppressed'):
            await asyncio.sleep(.01)
    finally:
        await finish(chat, bridge)
    assert not sent
    assert [item['reason'] for item in events(store, 'qq_suppressed')] == ['message_recalled']


# --- what is waiting, being decided on, or being written ------------------------------------------

def take_back(store, flow, content):
    message = stored(store, content)
    assert store.recall_message(GROUP, message['id'])['new']
    flow.withdraw(GROUP, message['id'])


@pytest.mark.anyio
async def test_one_of_several_waiting_lines(setup):
    store, _, chat, flow, sent, _ = setup
    try:
        for line in ('一', '二', '三'):
            await send(flow, line)
        take_back(store, flow, '二')
        await drain(flow)
        assert [value for _, value, _ in sent] == ['一\n三']
        await send(flow, '四')
        take_back(store, flow, '四')
        await drain(flow)
        assert len(sent) == 1 and not flow._debounce_batches and not flow._debounce_futures
    finally:
        await flow.close()


@pytest.mark.anyio
@pytest.mark.parametrize('begun', [False, True])
async def test_the_rest_is_answered_when_a_line_of_the_reply_is_taken_back(setup, begun):
    store, _, chat, flow, sent, _ = setup
    chat.blocker, chat.begun = asyncio.Event(), begun
    try:
        await send(flow, '一')
        await send(flow, '二')
        await asyncio.wait_for(chat.entered.wait(), 30)
        take_back(store, flow, '二')
        await drain(flow)                                       # the held request was dropped, not waited for
        assert [call[2] for call in chat.calls] == ['一\n二', '一'] and [value for _, value, _ in sent] == ['一']
        await send(flow, '三')
        await drain(flow)
        assert sent[-1][1] == '三'
    finally:
        chat.blocker.set()
        await flow.close()


@pytest.mark.anyio
async def test_the_only_line_is_taken_back(setup):
    store, _, chat, flow, sent, _ = setup
    chat.blocker = asyncio.Event()
    try:
        await send(flow, '一')
        await asyncio.wait_for(chat.entered.wait(), 30)
        take_back(store, flow, '一')
        await drain(flow)
        assert len(chat.calls) == 1 and not sent
    finally:
        chat.blocker.set()
        await flow.close()


@pytest.mark.anyio
async def test_someone_elses_recall_does_not_touch_the_reply(setup):
    store, _, chat, flow, sent, _ = setup
    chat.blocker = asyncio.Event()
    store.add_message(GROUP, '404', 'user', '说错了')
    try:
        await send(flow, '一')
        await asyncio.wait_for(chat.entered.wait(), 30)
        take_back(store, flow, '说错了')
        chat.blocker.set()
        await drain(flow)
        assert [value for _, value, _ in sent] == ['一'] and len(chat.calls) == 1
    finally:
        chat.blocker.set()
        await flow.close()


@pytest.mark.anyio
async def test_taken_back_while_the_planner_decides(setup):
    store, _, chat, flow, sent, _ = setup
    store.upsert_scope({'id': GROUP, 'plan_enabled': True, 'proactive_reply': True, 'trigger_at': False})
    deciding, decide, plain = asyncio.Event(), asyncio.Event(), chat.provider.complete

    async def complete(messages, **kwargs):
        deciding.set()
        await decide.wait()
        return await plain(messages, **kwargs)
    chat.provider.complete = complete
    try:
        await send(flow, '一', direct=False)
        await send(flow, '二', direct=False)
        await asyncio.wait_for(deciding.wait(), 30)
        take_back(store, flow, '二')
        decide.set()
        await drain(flow)
        assert [call[2] for call in chat.calls] == ['一'] and [value for _, value, _ in sent] == ['一']
    finally:
        decide.set()
        await flow.close()


@pytest.mark.anyio
async def test_after_a_tool_ran_the_reply_is_only_not_sent(setup):
    from shiori.reply_turn import reply_acted
    store, _, chat, flow, sent, _ = setup
    chat.blocker, plain = asyncio.Event(), chat.respond

    async def respond(*args, **kwargs):
        reply_acted()
        return await plain(*args, **kwargs)
    chat.respond = respond
    try:
        await send(flow, '一')
        await send(flow, '二')
        await asyncio.wait_for(chat.entered.wait(), 30)
        take_back(store, flow, '二')
        await asyncio.sleep(.05)
        assert flow._writing                                    # still running: the tool must be able to finish
        chat.blocker.set()
        await drain(flow)
        assert len(chat.calls) == 1 and not sent                # and nothing is carried out twice
    finally:
        chat.blocker.set()
        await flow.close()


# --- the store ------------------------------------------------------------------------------------

def test_what_was_kept_from_it_alone_is_forgotten(tmp_path):
    store = Store(tmp_path)
    first, second = (store.add_message(GROUP, '101', 'user', value) for value in ('我住在北京', '我养猫'))
    other = store.add_message('qq:group:303', '101', 'user', '别的群')
    only = store.create_memory({'scope_id': GROUP, 'user_id': '101', 'content': '住在北京', 'source_ids': [first['id']]})
    both = store.create_memory({'scope_id': GROUP, 'user_id': '101', 'content': '在北京养猫', 'source_ids': [first['id'], second['id']]})
    assert store.recall_message(GROUP, first['id']) == {'new': True, 'memories': 1}
    assert store.recall_message(GROUP, first['id']) == {'new': False, 'memories': 0}
    left = {item['id'] for item in store.list_memories(scope_id=GROUP)}
    assert both['id'] in left and only['id'] not in left
    assert store.recall_message(GROUP, second['id'])['memories'] == 1
    assert store.recalled_messages(GROUP) == store.withheld_messages(GROUP) == {first['id'], second['id']}
    assert store.recalled_messages('qq:group:303') == set() and not store.blocked_memory_sources(GROUP)
    for scope, key in ((GROUP, other['id']), (GROUP, 'missing')):
        with pytest.raises((ValueError, KeyError)):
            store.recall_message(scope, key)
    store.close()
    again = Store(tmp_path)
    assert again.recalled_messages(GROUP) == {first['id'], second['id']}
    with again._conn:
        plan = again._conn.execute("EXPLAIN QUERY PLAN SELECT rowid,data FROM events WHERE kind=? AND +rowid>?", ('x', 0)).fetchall()
    assert 'events_kind_time' in plan[0][-1]
    again.close()
