"""Recover only complete, offered calls at the end of a QQ reply."""
import pytest

from shiori.chat import _trailing_tool_calls
from shiori.provider import ProviderError
from test_imagegen import COMFY, FIELDS, make_chat
from test_sticker_tool import GROUP, Model, answer, anyio_backend, call, make, offered

STICKER = 'send_sticker(category="嫌弃", meaning="极其嫌弃")'


def events(store):
    return [row['details'] for row in store.list_events() if row['kind'] == 'tool_call_as_text']


@pytest.mark.anyio
@pytest.mark.parametrize('suffix', [
    STICKER, f'`{STICKER}`', f'[{STICKER}]',
    f'```tool_code\n{STICKER}\n```', f'```python\n{STICKER}\n```',
])
async def test_queued_sticker(make, suffix):
    model = Model(answer('好烦啊\n\n' + suffix))
    store, _, chat = make(model, ('嫌弃',))
    result = await chat.respond(GROUP, '303', '发个表情包')
    assert result['reply'] == '好烦啊'
    assert result['reply_parts'] == ['好烦啊']
    assert [(a['tool'], a['ok']) for a in result['actions']] == [('send_sticker', True)]
    assert events(store) == [dict(scope_id=GROUP, tool='send_sticker', executed=True, reason='executed')]
    assert len(model.seen) == 1


@pytest.mark.anyio
@pytest.mark.parametrize('suffix, reason', [
    (STICKER, 'invalid_arguments'),
    ('recall_memory(query="昨天")', 'not_queued'),
])
async def test_remove_without_running(make, suffix, reason):
    model = Model(answer('好\n' + suffix))
    store, _, chat = make(model)
    result = await chat.respond(GROUP, '303', '发个表情包')
    assert result['reply'] == '好' and not result['actions']
    assert events(store) == [dict(scope_id=GROUP, tool=suffix.split('(')[0], executed=False, reason=reason)]


@pytest.mark.anyio
async def test_unavailable(make):
    model = Model(answer('好\n' + STICKER))
    store, _, chat = make(model, ())
    result = await chat.respond(GROUP, '303', '发个表情包')
    assert not offered(model.seen[0]['tools'])
    assert result['reply'] == '好\n' + STICKER and not events(store)


@pytest.mark.anyio
async def test_local_turn(make, monkeypatch):
    content = '好\nrecall_memory(query="昨天")'
    model = Model(answer(content))
    store, _, chat = make(model)
    monkeypatch.setattr(chat, '_local_turn', lambda *args: True)
    result = await chat.respond('web:default', 'owner', '你好')
    assert any(t['function']['name'] == 'recall_memory' for t in model.seen[0]['tools'])
    assert result['reply'] == content and not events(store)


@pytest.mark.anyio
async def test_already_queued(make):
    model = Model(answer('好\n' + STICKER, [call('嫌弃')]))
    store, _, chat = make(model, ('嫌弃',))
    result = await chat.respond(GROUP, '303', '发个表情包')
    assert result['reply'] == '好'
    assert len(result['actions']) == 1 and result['actions'][0]['ok']
    assert events(store) == [dict(scope_id=GROUP, tool='send_sticker', executed=False, reason='already_done')]


@pytest.mark.anyio
async def test_queued_extension(make_chat):
    model = Model(answer('好呀\ngenerate_image(prompt="an orange cat")'))
    service = dict(id='main', kind='comfyui', workflow=COMFY, workflow_fields=FIELDS)
    store, _, chat, _ = make_chat(model, services=[service])
    result = await chat.respond(GROUP, '303', '画只猫')
    assert result['reply'] == '好呀'
    assert [(a['tool'], a['ok']) for a in result['actions']] == [('generate_image', True)]
    assert events(store) == [dict(scope_id=GROUP, tool='generate_image', executed=True, reason='executed')]
    chat.extensions.discard_actions(result['actions'])


@pytest.mark.anyio
async def test_empty_after_removal_uses_existing_error(make):
    store, _, chat = make(Model(answer(STICKER)), ('嫌弃',))
    with pytest.raises(ProviderError, match='模型未返回文本'):
        await chat.respond(GROUP, '303', '发个表情包')
    assert events(store)[0]['executed']


@pytest.mark.anyio
async def test_consecutive_calls_stop_at_unknown_name(make):
    content = f'好\nunknown()\n{STICKER}\n{STICKER}'
    store, _, chat = make(Model(answer(content)), ('嫌弃',))
    result = await chat.respond(GROUP, '303', '发个表情包')
    assert result['reply'] == '好\nunknown()'
    assert len(result['actions']) == 1
    assert [e['reason'] for e in reversed(events(store))] == ['executed', 'already_done']


TOOLS = [{'function': {'name': 'send_sticker'}}]


@pytest.mark.parametrize('line', [
    STICKER + '\n再见', '示例 ' + STICKER, STICKER + ' # 示例', 'obj.' + STICKER,
    'send_sticker("嫌弃")', 'send_sticker(**params)', 'send_sticker(category=get())',
    'send_sticker(category=["嫌弃"])', 'send_sticker(category=None)', 'send_sticker(category=)',
    'send_sticker(a=1, a=2)', f'```python\n示例\n{STICKER}\n```',
])
def test_preserve_prose_and_code(line):
    content = '好\n' + line
    assert _trailing_tool_calls(content, TOOLS) == (content, [])


def test_only_four_trailing_calls_in_source_order():
    content = '好' + ''.join(f'\nsend_sticker(n={i})' for i in range(5))
    reply, calls = _trailing_tool_calls(content, TOOLS)
    assert reply == '好\nsend_sticker(n=0)'
    assert calls == [('send_sticker', {'n': i}) for i in range(1, 5)]

