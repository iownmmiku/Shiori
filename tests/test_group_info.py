"""Group lookups through the same fake NapCat as the poke tests."""
import json

import pytest

from shiori.extension_host import ToolCall
from test_poke import GROUP, PRIVATE, Model, answer, anyio_backend, make


def ok(data):
    return {'status': 'ok', 'retcode': 0, 'data': data}


def call(**args):
    return ToolCall(GROUP, '10100', 'qq:10100', 'default', args)


def test_tools_only_in_selected_napcat_groups(make):
    store, _, chat, _, _ = make(enabled=False)
    tools = {'group_member_info', 'group_info'}

    def offered(scope_id):
        schemas = chat._request_tools(store.get_scope(scope_id), '10100', '谁是群主', {})
        return tools.intersection(s['function']['name'] for s in schemas or [])

    assert not offered(GROUP)
    chat.extensions.set_enabled('group_info', True)
    assert offered(GROUP) == tools
    assert not offered(PRIVATE)
    for scope in ('qqofficial:group:20200', 'qq:group:abc', 'web:default'):
        store.upsert_scope({'id': scope})
        assert not offered(scope)
    for setting in ('30300', PRIVATE):
        chat.extensions.set_config('group_info', {'chats': setting})
        assert not offered(GROUP)
    for setting in ('30300，20200', GROUP):
        chat.extensions.set_config('group_info', {'chats': setting})
        assert offered(GROUP) == tools
    chat.extensions.qq = None
    assert not offered(GROUP)


@pytest.mark.anyio
@pytest.mark.parametrize('role, label', [('owner', '群主'), ('admin', '管理员'), ('member', '成员')])
async def test_member_lookup_and_cache(make, role, label):
    data = {'card': '名片', 'nickname': '昵称', 'role': role, 'title': '画师', 'level': '8', 'age': 23}
    _, _, chat, _, socket = make(enabled=False, answers={'get_group_member_info': ok(data)})
    host = chat.extensions
    host.set_enabled('group_info', True)
    result = await host.call_tool('group_member_info', call(group_id='30300'))
    assert result == {'ok': True, 'user_id': '10100', 'name': '名片', 'nickname': '昵称',
                      'role': label, 'title': '画师', 'level': '8'}
    assert await host.call_tool('group_member_info', call()) == result
    data.update(card='', title='')
    other = await host.call_tool('group_member_info', call(user_id='10200'))
    assert other['user_id'] == '10200' and other['name'] == '昵称' and 'title' not in other
    for invalid in ('1234', '1' * 13, 'abcde', 10100):
        with pytest.raises(ValueError):
            await host.call_tool('group_member_info', call(user_id=invalid))
    assert [a['params'] for a in socket.actions] == [
        {'group_id': 20200, 'user_id': user, 'no_cache': False} for user in (10100, 10200)]


@pytest.mark.anyio
async def test_group_returns_only_owner_and_up_to_twenty_admins(make):
    members = [{'role': 'member', 'user_id': 10100, 'nickname': '路人'}]
    members.extend({'role': 'admin', 'user_id': i, 'nickname': '管理', 'age': 22} for i in range(11000, 11021))
    members.append({'role': 'owner', 'user_id': 12000, 'card': '群主名片'})
    answers = {'get_group_info': ok({'group_name': '画室', 'member_count': 23}),
               'get_group_member_list': ok(members)}
    _, _, chat, _, socket = make(enabled=False, answers=answers)
    chat.extensions.set_enabled('group_info', True)
    result = await chat.extensions.call_tool('group_info', call(group_id='30300'))
    assert result == {'ok': True, 'group_name': '画室', 'member_count': 23,
                      'owner': {'user_id': '12000', 'name': '群主名片'},
                      'admins': [{'user_id': str(i), 'name': '管理'} for i in range(11000, 11020)]}
    assert await chat.extensions.call_tool('group_info', call()) == result
    assert [(a['action'], a['params']) for a in socket.actions] == [
        ('get_group_info', {'group_id': 20200}), ('get_group_member_list', {'group_id': 20200})]


@pytest.mark.anyio
@pytest.mark.parametrize('failed', [False, True])
async def test_merged_lookup_uses_selected_sender_and_reports_failure(make, failed):
    reply = {'status': 'failed', 'retcode': 1} if failed else ok({'nickname': '小鱼', 'role': 'member'})
    model = Model()
    store, _, chat, _, socket = make(model, enabled=False, answers={'get_group_member_info': reply})
    chat.extensions.set_enabled('group_info', True)
    entries = [{'message': store.add_message(GROUP, user, 'user', text), 'text': text, 'images': []}
               for user, text in [('10100', '我的头衔是什么'), ('10200', '你好')]]
    args = {'for_message': entries[0]['message']['id'][:8]}
    tool = {'id': 'call-1', 'type': 'function',
            'function': {'name': 'group_member_info', 'arguments': json.dumps(args)}}
    model.turns.extend([answer('', [tool]), answer('嗯。')])
    await chat.respond_group(GROUP, entries)
    assert {'group_info', 'group_member_info'} <= {t['function']['name'] for t in model.seen[0]['tools']}
    assert socket.named('get_group_member_info')[0]['params']['user_id'] == 10100
    output = next(m['content'] for m in model.seen[1]['messages'] if m['role'] == 'tool')
    assert ('查不到这位群成员的信息' if failed else '小鱼') in output
