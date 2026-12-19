"""Emoji reactions (贴表情) on messages she does not answer, as the bundled `react` extension.

The Planner, which reads the message anyway, gets one more field to fill; a
message she does answer, and every chat where the extension is off, stays as
it was. All transports and models here are local fixtures.
"""
import asyncio
import json

import pytest

from shiori.extensions.react import main as react_main
from shiori.planner_result import parse_plan
from shiori.runtime_logs import KIND_LABELS
from test_poke import GROUP, SELF, anyio_backend, answer, make  # noqa: F401

DEFAULT_NAMES = '赞、爱心、抱抱、鼓掌、庆祝、加油、笑哭、捂脸、吃瓜、doge、疑问、惊喜、流汗、无奈、委屈、OK'


class Planner:
    """Decides every message with `plan`; other requests get plain words."""

    def __init__(self, **plan):
        self.plan, self.planned, self.chats = plan, [], 0

    async def complete(self, messages, **kwargs):
        if kwargs.get('purpose') != 'planner':
            self.chats += kwargs.get('purpose', 'chat') == 'chat'
            return answer('嗯。')
        self.planned.append(messages[0]['content'])
        payload = json.loads(messages[1]['content'])
        return answer(json.dumps({'action': 'skip', 'target_message_id': payload['current_message_id'],
            'target_user_id': payload['current_user_id'], 'addressed_to_bot': False, 'intent': '', 'reason': '闲聊',
            'needed_info': [], 'value': 10, 'audience': 'group', **self.plan}, ensure_ascii=False))


@pytest.fixture
def group(make):
    def build(model, answers=None, on=True, **config):
        store, settings, chat, bridge, socket = make(model, answers, enabled=False)
        settings.config['planner'].update(group_batch_ms=0, min_interval_ms=0)
        settings.config['debounce']['enabled'] = False
        store.upsert_scope({'id': GROUP, 'plan_enabled': True, 'proactive_reply': True, 'cooldown_seconds': 0})
        if on:
            chat.extensions.set_enabled('react', True)
            chat.extensions.set_config('react', {'chance': 100, **config})
        return store, settings, chat, bridge, socket
    return build


async def say(bridge, identifier, text, *, user=10100, at=False):
    await bridge.handle_event({'post_type': 'message', 'message_type': 'group', 'group_id': 20200, 'self_id': SELF,
        'user_id': user, 'message_id': identifier, 'sender': {'card': '小明'},
        'message': ([{'type': 'at', 'data': {'qq': str(SELF)}}] if at else []) + [{'type': 'text', 'data': {'text': text}}]})
    social = bridge.chat.social
    while social._jobs:
        await asyncio.wait_for(asyncio.gather(*list(social._jobs), return_exceptions=True), 10)


def reactions(store):
    return [item for item in store.list_events() if item['kind'] == 'qq_reaction']


@pytest.mark.anyio
async def test_a_message_she_does_not_answer_gets_the_emoji_the_planner_chose(group):
    model = Planner(reaction='笑哭')
    store, _, _, bridge, socket = group(model)
    await say(bridge, 501, '我把盐当成糖放进咖啡里了')
    assert [(a['action'], a['params']) for a in socket.actions] == [
        ('set_msg_emoji_like', {'message_id': '501', 'emoji_id': '182', 'set': True})]
    assert DEFAULT_NAMES in model.planned[0] and len(model.planned) == 1 and not model.chats
    [event] = reactions(store)
    assert event['details']['delivery_status'] == 'sent' and event['details']['emoji'] == '笑哭'
    assert [m['role'] for m in store.list_messages(GROUP)] == ['user']      # nothing said, nothing stored
    assert KIND_LABELS['qq_reaction'] == '贴表情'
    await say(bridge, 502, '然后我又喝了一口尝了尝')                         # within the interval
    assert len(socket.actions) == 1 and 'reaction' not in model.planned[1]


@pytest.mark.anyio
async def test_without_the_extension_the_planner_request_is_unchanged(group):
    model = Planner(reaction='笑哭')
    _, _, chat, bridge, socket = group(model, on=False)
    await say(bridge, 501, '我把盐当成糖放进咖啡里了')
    assert 'reaction' not in model.planned[0] and not socket.actions
    chat.extensions.set_enabled('react', True)
    chat.extensions.context('react').state['roll'] = lambda: .5            # the default chance is 50%: not this time
    await say(bridge, 502, '然后我又喝了一口尝了尝')
    chat.extensions.context('react').state['roll'] = lambda: .49
    await say(bridge, 503, '结果还是咸的救命')
    assert model.planned[1] == model.planned[0] and model.planned[2].startswith(model.planned[0])
    assert len(socket.actions) == 1


@pytest.mark.anyio
async def test_nothing_is_put_on_a_message_she_answers_or_did_not_choose_one_for(group):
    model = Planner(reaction='笑哭', action='reply', intent='回应', value=95, audience='bot', addressed_to_bot=True)
    store, _, _, bridge, socket = group(model)
    store.upsert_scope({'id': GROUP, 'trigger_at': False})                  # the Planner decides about an @ too
    await say(bridge, 501, '你觉得呢', at=True)
    assert model.chats == 1 and not [a for a in socket.actions if a['action'] == 'set_msg_emoji_like']
    for number, chosen in enumerate(['', '火箭', None, 182, ['赞'], {'name': '赞'}]):
        model.plan = {'reaction': chosen}
        await say(bridge, 600 + number, f'随便说点什么{number}')
    assert not reactions(store) and len(model.planned) == 7


@pytest.mark.anyio
async def test_a_reply_held_back_by_the_threshold_may_still_get_one(group):
    model = Planner(reaction='赞', action='reply', intent='夸一句', value=5)
    store, _, _, bridge, socket = group(model)
    await say(bridge, 501, '我终于把论文写完了')
    assert not model.chats and socket.actions[0]['params']['emoji_id'] == '76'


@pytest.mark.anyio
@pytest.mark.parametrize('answers,status', [({'set_msg_emoji_like': {'status': 'failed', 'retcode': 100}}, 'refused'),
                                            ({'set_msg_emoji_like': 'silent'}, 'unknown')])
async def test_a_failure_is_logged_and_not_repeated(group, monkeypatch, answers, status):
    monkeypatch.setattr(react_main, 'TIMEOUT', .5)
    store, _, _, bridge, socket = group(Planner(reaction='赞'), answers)
    await say(bridge, 501, '我终于把论文写完了')
    await say(bridge, 502, '明天去答辩好紧张')
    assert [event['details']['delivery_status'] for event in reactions(store)] == [status] and len(socket.actions) == 1


@pytest.mark.anyio
async def test_where_it_is_not_offered(group):
    model = Planner(reaction='赞')
    store, settings, chat, bridge, socket = group(model, chats='30300')
    await say(bridge, 501, '我终于把论文写完了')
    chat.extensions.set_config('react', {'chats': 'qq:group:20200', 'emojis': '坏行\n多余 的 1\n'})
    await say(bridge, 502, '明天去答辩好紧张')                                # no usable emoji
    chat.extensions.set_config('react', {'emojis': '👍 128077'})
    settings.config['planner']['structured_output'] = 'json_schema'
    await say(bridge, 503, '希望老师别问太难')
    assert all('reaction' not in prompt for prompt in model.planned) and len(model.planned) == 3 and not socket.actions
    settings.config['planner']['structured_output'] = 'auto'
    model.plan = {'reaction': '👍'}
    await say(bridge, 504, '老师人很好都过了')
    assert socket.actions[0]['params']['emoji_id'] == '128077'


@pytest.mark.anyio
async def test_a_broken_offer_or_handler_changes_nothing(group):
    model = Planner(reaction='赞')
    store, _, chat, bridge, socket = group(model)
    record = chat.extensions.records['react']
    offer, handler = record.quiet[0]
    record.quiet[:] = [(lambda message: 1 / 0, handler), (offer, lambda message, name: 1 / 0)]
    await say(bridge, 501, '我终于把论文写完了')
    errors = [item['message'] for item in store.list_events() if item['details'].get('extension') == 'react']
    assert sorted(errors) == ['扩展决定能否回应时出错', '扩展回应消息时出错'] and len(model.planned) == 1
    chat.extensions.set_enabled('react', False)
    assert not record.quiet or not record.loaded
    await say(bridge, 502, '明天去答辩好紧张')
    assert 'reaction' not in model.planned[1]


def test_the_emoji_setting_and_the_plan_field():
    assert react_main.emojis('赞 76\n 抱抱，49 \n赞 1\n坏"名 3\n太长太长太长太长太长太长太长 5\n空\n') == {'赞': '76', '抱抱': '49'}
    assert len(react_main.emojis('\n'.join(f'n{i} {i}' for i in range(40)))) == react_main.MAX_EMOJIS
    plan = json.dumps({'action': 'skip', 'target_message_id': 'm', 'target_user_id': 'u', 'addressed_to_bot': False,
                       'intent': '', 'reason': '', 'reaction': ' 赞 '}, ensure_ascii=False)
    assert 'reaction' not in parse_plan(plan, message_id='m', user_id='u')
    assert parse_plan(plan, message_id='m', user_id='u', reactions=('赞',))['reaction'] == '赞'
