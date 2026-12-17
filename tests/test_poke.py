"""Poking (戳一戳) through NapCat, as the bundled `poke` extension.

NapCat reports a poke as a notice (notice_type=notify, sub_type=poke) with the
member who poked (user_id) and the one poked (target_id). The OneBot bridge
hands QQ notices to extensions (ext.on_notice) and lets them act through
ext.qq; the poke extension answers a poke at her (poke back, or a text reply
as if she had been @-ed) and, with `tool` on, gives the chat model send_poke,
which pokes the member a reply answers once its text has gone out.
"""
import asyncio
import json
from copy import deepcopy

import pytest

from shiori import social
from shiori.chat import ChatService
from shiori.db import Store
from shiori.extension_host import ExtensionHost, Notice
from shiori.extensions.poke import main as poke_main
from shiori.onebot import OneBotBridge
from shiori.settings import DEFAULTS

GROUP, PRIVATE = 'qq:group:20200', 'qq:private:10100'
SELF = 99900


@pytest.fixture
def anyio_backend():
    return 'asyncio'


class Config:
    def __init__(self):
        self.config = deepcopy(DEFAULTS)
        self.config['onebot'].update(enabled=True, chat_policy='blacklist')
        self.config['model'].update(base_url='https://fixture.invalid/v1', model='fixture')
        self.config['output'].update(mode='model', interval_ms=0)
        self.config['stickers'].update(send_probability=0)

    def get(self):
        return deepcopy(self.config)


def answer(content='', calls=()):
    message = {'role': 'assistant', 'content': content}
    if calls:
        message['tool_calls'] = list(calls)
    return {'content': content, 'tool_calls': list(calls), 'message': message,
            'usage': {'input_tokens': 1, 'output_tokens': 1}}


POKE_CALL = {'id': 'call-1', 'type': 'function', 'function': {'name': 'send_poke', 'arguments': '{}'}}


class Model:
    """Plays the chat model's turns in order; other purposes get an empty object."""

    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    async def complete(self, messages, **kwargs):
        if kwargs.get('purpose', 'chat') != 'chat':
            return answer('{}')
        self.seen.append({'messages': messages, 'tools': kwargs.get('tools') or []})
        return self.turns.pop(0) if self.turns else answer('嗯。')


class Socket:
    """A NapCat that answers every action; `answers` overrides the answer per action."""

    def __init__(self, bridge, answers=None):
        self.bridge, self.actions, self.answers = bridge, [], dict(answers or {})

    async def send_json(self, action):
        self.actions.append(action)
        reply = self.answers.get(action['action'], {'status': 'ok', 'retcode': 0, 'data': None})
        if reply == 'silent':
            return
        if action['action'].startswith('send_') and action['action'].endswith('_msg'):
            reply = {'status': 'ok', 'retcode': 0, 'data': {'message_id': len(self.actions)}}
        self.bridge._pending[action['echo']][1].set_result(reply)

    def named(self, *names):
        return [action for action in self.actions if action['action'] in names]


@pytest.fixture
def make(tmp_path):
    made = []

    def build(model=None, answers=None, enabled=True, **config):
        store, settings = Store(tmp_path / str(len(made))), Config()
        for scope_id in (GROUP, PRIVATE):
            store.upsert_scope({'id': scope_id, 'auto_memory': False, 'merge_window_ms': 0, 'plan_enabled': False})
        chat = ChatService(store, settings, model or Model())
        if enabled:
            chat.extensions.set_enabled('poke', True)
        if config:
            chat.extensions.set_config('poke', config)
        bridge = OneBotBridge(store, settings, chat)
        bridge._self_id = str(SELF)
        socket = bridge._socket = Socket(bridge, answers)
        made.append((store, chat, bridge))
        return store, settings, chat, bridge, socket
    yield build
    for store, chat, bridge in made:
        bridge._socket = None
        asyncio.run(bridge.stop())
        asyncio.run(chat.close())
        store.close()


def notice(user=10100, target=SELF, group=20200, sub_type='poke'):
    payload = {'post_type': 'notice', 'notice_type': 'notify', 'sub_type': sub_type, 'time': 1765700000,
               'self_id': SELF, 'user_id': user, 'target_id': target}
    if group:
        payload['group_id'] = group
    return payload


def state(chat):
    return chat.extensions.context('poke').state


async def settle(bridge):
    for _ in range(50):
        jobs = bridge._flow._jobs | bridge._flow._extension_jobs
        if not jobs:
            await asyncio.sleep(0)
            if not (bridge._flow._jobs | bridge._flow._extension_jobs):
                return
            continue
        await asyncio.wait_for(asyncio.gather(*list(jobs), return_exceptions=True), 10)


def test_the_extension_is_bundled_and_off_until_turned_on(tmp_path):
    store = Store(tmp_path)
    try:
        host = ExtensionHost(store, Config(), tmp_path)
        host.start()
        poke = next(item for item in host.list() if item['id'] == 'poke')
        assert poke['builtin'] and not poke['enabled'] and not poke['error']
        assert (poke['config']['reply'], poke['config']['chance'], poke['config']['text_share'], poke['config']['tool'],
                poke['config']['chats']) == ('poke', 100, 50, False, '')
        assert not host.hears_notices()
        assert host.set_enabled('poke', True)['tools'] == ['send_poke'] and host.hears_notices()
    finally:
        store.close()


@pytest.mark.anyio
async def test_a_poke_at_her_in_a_group_is_poked_back_without_a_model(make):
    model = Model()
    store, _, _, bridge, socket = make(model)
    await bridge.handle_event(notice())
    assert socket.actions == [{'action': 'group_poke', 'params': {'group_id': 20200, 'user_id': 10100},
                               'echo': socket.actions[0]['echo']}]
    assert not model.seen and not store.list_messages(GROUP)     # nothing said, nothing stored
    event = next(e for e in store.list_events() if e['kind'] == 'qq_poke')
    assert event['message'] == '戳一戳已发送' and event['details']['action'] == 'group_poke'


@pytest.mark.anyio
async def test_a_private_poke_is_poked_back_with_friend_poke(make):
    _, _, _, bridge, socket = make()
    await bridge.handle_event(notice(group=None))
    assert [(a['action'], a['params']) for a in socket.actions] == [('friend_poke', {'user_id': 10100})]


@pytest.mark.anyio
async def test_pokes_that_are_not_hers_to_answer(make):
    store, settings, chat, bridge, socket = make(enabled=False)
    await bridge.handle_event(notice())                          # the extension is off
    chat.extensions.set_enabled('poke', True)
    chat.extensions.set_config('poke', {'reply': 'off'})
    await bridge.handle_event(notice())                          # it answers nothing
    chat.extensions.set_config('poke', {'reply': 'poke', 'chats': '30300\nqq:private:10100'})
    await bridge.handle_event(notice())                          # this group is not one it names
    chat.extensions.set_config('poke', {'chats': ''})
    await bridge.handle_event(notice(user=10100, target=10200))  # members poking each other
    await bridge.handle_event(notice(user=SELF, target=10100))   # her own poke, reported back
    await bridge.handle_event(notice(sub_type='lucky_king'))
    await bridge.handle_event({**notice(), 'user_id': 'someone'})
    store.upsert_scope({'id': GROUP, 'enabled': False})
    await bridge.handle_event(notice())
    store.upsert_scope({'id': GROUP, 'enabled': True})
    settings.config['onebot']['bot_accounts'] = ['10100']        # another bot: it would poke back forever
    await bridge.handle_event(notice(user=10100))
    settings.config['onebot']['bot_accounts'] = []
    settings.config['onebot']['blocked_groups'] = ['20200']
    await bridge.handle_event(notice())
    assert socket.actions == []


@pytest.mark.anyio
async def test_the_chats_setting_takes_group_numbers_and_chat_ids(make):
    _, _, _, bridge, socket = make(chats='20200，qq:group:1\nnot-a-chat')
    await bridge.handle_event(notice())
    await bridge.handle_event(notice(group=None))                # the private chat is not named
    assert [a['action'] for a in socket.actions] == ['group_poke']
    assert poke_main.chats('  ') is None
    assert poke_main.chats('20200 qq:private:10100') == {GROUP, PRIVATE}


@pytest.mark.anyio
async def test_send_poke_is_tried_only_when_the_connector_refuses_group_poke(make, monkeypatch):
    refused = {'status': 'failed', 'retcode': 1404, 'data': None, 'message': '不支持的Api'}
    store, _, chat, bridge, socket = make(answers={'group_poke': refused})
    await bridge.handle_event(notice())
    assert [a['action'] for a in socket.actions] == ['group_poke', 'send_poke']
    assert socket.actions[1]['params'] == {'group_id': 20200, 'user_id': 10100}
    # No answer at all: it may have gone through, so nothing more is tried.
    monkeypatch.setattr(poke_main, 'TIMEOUT', .5)
    socket.actions.clear()
    socket.answers['group_poke'] = 'silent'
    assert await state(chat)['poke'](GROUP, 10100) is False
    assert [a['action'] for a in socket.actions] == ['group_poke']
    event = [e for e in store.list_events() if e['kind'] == 'qq_poke'][0]
    assert event['details']['delivery_status'] == 'unknown' and event['details']['actions'] == ['group_poke']
    # A private chat pokes only the friend it is with.
    socket.actions.clear()
    assert await state(chat)['poke'](PRIVATE, 10200) is False and socket.actions == []


@pytest.mark.anyio
async def test_one_poke_per_member_a_minute_and_one_answer_per_chat_in_twenty_seconds(make):
    _, _, chat, bridge, socket = make()
    poked_at, answered_at = state(chat)['poked_at'], state(chat)['answered_at']
    pokes = lambda: [a['params']['user_id'] for a in socket.named('group_poke')]
    await bridge.handle_event(notice(user=10100))
    await bridge.handle_event(notice(user=10100))                 # the same member again
    await bridge.handle_event(notice(user=10200))                 # someone else, inside the chat's 20 s
    assert pokes() == [10100]
    answered_at[GROUP] -= poke_main.CHAT_SECONDS + 1
    await bridge.handle_event(notice(user=10300))
    await bridge.handle_event(notice(user=10200))                 # counted 20 s ago: still in its minute
    assert pokes() == [10100, 10300]
    for key in list(poked_at):
        poked_at[key] -= poke_main.MEMBER_SECONDS + 1
    answered_at[GROUP] -= poke_main.CHAT_SECONDS + 1
    await bridge.handle_event(notice(user=10100))
    assert pokes() == [10100, 10300, 10100]


@pytest.mark.anyio
async def test_the_chance_is_drawn_per_counted_poke_and_quiet_hours_answer_none(make, monkeypatch):
    _, _, chat, bridge, socket = make(chance=50)
    rolls = iter([.6, .4])
    state(chat)['roll'] = lambda: next(rolls)
    await bridge.handle_event(notice(user=10100))                 # 0.6: not answered
    await bridge.handle_event(notice(user=10200))                 # 0.4: answered; a miss holds no chat cooldown
    assert [a['params']['user_id'] for a in socket.named('group_poke')] == [10200]
    monkeypatch.setattr(social, '_quiet', lambda *args, **kwargs: True)
    state(chat)['roll'] = lambda: 0.0
    state(chat)['answered_at'].clear()
    await bridge.handle_event(notice(user=10300))
    assert len(socket.named('group_poke')) == 1


@pytest.mark.anyio
async def test_replying_in_words_hands_the_poke_to_the_reply_flow_as_if_she_was_at_ed(make):
    model = Model(answer('干嘛戳我啦'))
    store, _, _, bridge, socket = make(model, reply='reply')
    store.add_message(GROUP, '10100', 'user', '早', sender_name='小明', platform_message_id='1')
    await bridge.handle_event(notice(user=10100))
    await settle(bridge)
    poke = [m for m in store.list_messages(GROUP) if m['content'] == poke_main.POKE_TEXT][0]
    assert poke['user_id'] == '10100' and poke['metadata']['at_bot'] is True
    assert poke['metadata']['sender_name'] == '小明' and poke['metadata']['from_extension'] == 'poke'
    assert poke_main.POKE_TEXT in json.dumps(model.seen[0]['messages'], ensure_ascii=False)
    sent = socket.named('send_group_msg')
    assert [a['params']['message'][0]['data']['text'] for a in sent] == ['干嘛戳我啦']
    assert not socket.named('group_poke', 'send_poke')


@pytest.mark.anyio
async def test_the_mixed_mode_pokes_back_or_answers_in_words_by_its_share(make):
    model = Model(answer('又戳我'))
    store, _, chat, bridge, socket = make(model, reply='mixed', text_share=30)
    answered_at = state(chat)['answered_at']
    rolls = iter([.5, .1])                                        # 50 >= 30: poke back; 10 < 30: in words
    state(chat)['roll'] = lambda: next(rolls)
    await bridge.handle_event(notice(user=10100))
    assert [a['params']['user_id'] for a in socket.named('group_poke')] == [10100]
    answered_at[GROUP] -= poke_main.CHAT_SECONDS + 1
    await bridge.handle_event(notice(user=10200))
    await settle(bridge)
    poke = [m for m in store.list_messages(GROUP) if m['content'] == poke_main.POKE_TEXT]
    assert [m['user_id'] for m in poke] == ['10200'] and poke[0]['metadata']['at_bot'] is True
    assert [a['params']['message'][0]['data']['text'] for a in socket.named('send_group_msg')] == ['又戳我']
    assert len(socket.named('group_poke')) == 1


@pytest.mark.anyio
@pytest.mark.parametrize('share, action', [(0, 'group_poke'), (100, None)])
async def test_the_mixed_share_at_its_ends_always_pokes_back_or_always_answers_in_words(make, share, action):
    store, _, chat, bridge, socket = make(Model(answer('嗯？')), reply='mixed', text_share=share, chance=50)
    rolls = iter([.4, .99 if share == 0 else 0.0])                # answered at 50%, then the share decides
    state(chat)['roll'] = lambda: next(rolls)
    await bridge.handle_event(notice())
    await settle(bridge)
    poked_back = bool(socket.named('group_poke'))
    in_words = any(m['content'] == poke_main.POKE_TEXT for m in store.list_messages(GROUP))
    assert (poked_back, in_words) == ((True, False) if action else (False, True))


@pytest.mark.anyio
async def test_a_member_she_has_not_heard_from_is_named_by_the_connector(make):
    member = {'status': 'ok', 'retcode': 0, 'data': {'user_id': 10500, 'nickname': '路人', 'card': '群名片'}}
    store, _, _, bridge, socket = make(Model(answer('在呢')), answers={'get_group_member_info': member}, reply='reply')
    await bridge.handle_event(notice(user=10500))
    await settle(bridge)
    assert socket.named('get_group_member_info')[0]['params'] == {'group_id': 20200, 'user_id': 10500}
    poke = [m for m in store.list_messages(GROUP) if m['content'] == poke_main.POKE_TEXT][0]
    assert poke['metadata']['sender_name'] == '群名片'


def offered(tools):
    return any(tool['function']['name'] == 'send_poke' for tool in tools or [])


def test_the_poke_tool_is_offered_only_where_it_is_turned_on(make):
    store, _, chat, _, _ = make()
    assert not offered(chat._request_tools(store.get_scope(GROUP), '10100', '你好', {}))   # off by default
    chat.extensions.set_config('poke', {'tool': True})
    for scope_id in ('qqofficial:group:7', 'web:default'):
        store.upsert_scope({'id': scope_id})
    assert offered(chat._request_tools(store.get_scope(GROUP), '10100', '你好', {}))
    assert offered(chat._request_tools(store.get_scope(PRIVATE), '10100', '你好', {}))
    assert not offered(chat._request_tools(store.get_scope('qqofficial:group:7'), '10100', '你好', {}))
    assert not offered(chat._request_tools(store.get_scope('web:default'), 'owner', '你好', {}))
    chat.extensions.set_config('poke', {'chats': 'qq:private:10100'})
    assert not offered(chat._request_tools(store.get_scope(GROUP), '10100', '你好', {}))
    chat.extensions.set_config('poke', {'chats': ''})
    store.upsert_scope({'id': GROUP, 'allow_tools': False})
    assert not offered(chat._request_tools(store.get_scope(GROUP), '10100', '你好', {}))


@pytest.mark.anyio
async def test_a_turn_merged_from_several_members_cannot_poke(make):
    model = Model(answer('你们好'))
    store, _, chat, _, _ = make(model, tool=True)
    entries = []
    for user, text in (('10100', '在吗'), ('10200', '在不在')):
        message = store.add_message(GROUP, user, 'user', text)
        entries.append({'message': message, 'text': text, 'images': []})
    await chat.respond_group(GROUP, entries)
    assert 'send_poke' not in [tool['function']['name'] for tool in model.seen[0]['tools']]


@pytest.mark.anyio
@pytest.mark.parametrize('scope_id, text, action', [(PRIVATE, 'send_private_msg', 'friend_poke'),
                                                     (GROUP, 'send_group_msg', 'group_poke')])
async def test_a_reply_that_asks_to_poke_pokes_after_its_text(make, scope_id, text, action):
    model = Model(answer('', [POKE_CALL]), answer('戳你一下~'))
    store, _, _, bridge, socket = make(model, tool=True)
    await asyncio.wait_for(bridge._flow.handle(scope_id, '10100', '陪我玩', [], {'at_bot': True}, direct=True), 10)
    await settle(bridge)
    assert [a['action'] for a in socket.actions] == [text, action]
    assert socket.actions[0]['params']['message'][0]['data']['text'] == '戳你一下~'
    assert socket.actions[-1]['params']['user_id'] == 10100
    assert 'send_poke' in model.seen[0]['messages'][0]['content']


@pytest.mark.anyio
async def test_a_poke_written_out_as_text_is_still_sent(make):
    model = Model(answer('好呀\nsend_poke()'))
    _, _, _, bridge, socket = make(model, tool=True)
    await asyncio.wait_for(bridge._flow.handle(PRIVATE, '10100', '戳我一下', [], {'at_bot': True}, direct=True), 10)
    await settle(bridge)
    assert socket.named('send_private_msg')[0]['params']['message'][0]['data']['text'] == '好呀'
    assert [a['params'] for a in socket.named('friend_poke')] == [{'user_id': 10100}]


@pytest.mark.anyio
async def test_no_poke_once_the_tool_was_turned_off_before_the_text_went_out(make):
    model = Model(answer('', [POKE_CALL]), answer('好'))
    _, _, chat, bridge, socket = make(model, tool=True)
    original = bridge._flow.emit

    async def emit(scope_id, text, metadata):
        chat.extensions.set_config('poke', {'tool': False})
        return await original(scope_id, text, metadata)
    bridge._flow.emit = emit
    await asyncio.wait_for(bridge._flow.handle(PRIVATE, '10100', '戳我', [], {'at_bot': True}, direct=True), 10)
    await settle(bridge)
    assert socket.named('send_private_msg') and not socket.named('friend_poke', 'send_poke')


@pytest.mark.anyio
async def test_notices_reach_only_loaded_extensions_and_their_errors_stay_theirs(make):
    store, _, chat, bridge, _ = make()
    heard = []

    def broken(item):
        raise RuntimeError('boom')
    record = chat.extensions.records['poke']
    record.notices[:] = [broken, heard.append]
    await bridge.handle_event({'post_type': 'notice', 'notice_type': 'group_increase', 'sub_type': 'approve',
                               'self_id': SELF, 'user_id': 10700, 'group_id': 20200})
    assert [(item.scope_id, item.user_id, item.kind) for item in heard] == [(GROUP, '10700', 'group_increase/approve')]
    assert isinstance(heard[0], Notice) and heard[0].data['notice_type'] == 'group_increase'
    assert any(e['kind'] == 'extension_error' for e in store.list_events())
    chat.extensions.set_enabled('poke', False)
    assert not chat.extensions.hears_notices()
    await bridge.handle_event(notice())
    assert len(heard) == 1


@pytest.mark.anyio
async def test_the_qq_handle_keeps_to_chats_she_may_talk_in(make):
    store, settings, chat, bridge, socket = make()
    qq = chat.extensions.context('poke').qq
    assert qq.self_id == str(SELF)
    assert (await qq.action(GROUP, 'get_group_info', {'group_id': 20200}))['status'] == 'ok'
    with pytest.raises(ValueError):
        await qq.action(GROUP, 'get group info', {})
    settings.config['onebot']['blocked_groups'] = ['20200']
    assert await qq.action(GROUP, 'get_group_info', {'group_id': 20200}) is None
    assert (await qq.deliver(GROUP, '10100', '你好'))['accepted'] is False
    assert (await qq.deliver('qq:private:10100', '10200', '你好'))['accepted'] is False    # someone else's private chat
    assert (await qq.deliver('qq:private:10100', '10100', ''))['accepted'] is False
    assert [a['action'] for a in socket.actions] == ['get_group_info']
