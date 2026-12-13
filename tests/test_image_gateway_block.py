"""Exercise the reply path and HTTP error classification without network access."""
import asyncio
import base64
import io
import json
from copy import deepcopy

import httpx
import pytest
from PIL import Image

from shiori.chat import ChatService
from shiori.db import Store
from shiori.provider import Provider, ProviderError
from shiori.settings import Settings


SCOPE = 'qq:private:101'
PAGE = '<html><body><h1>403 Forbidden</h1>Microsoft-Azure-Application-Gateway/v2</body></html>'
DENIED = (403, {'error': {'message': 'model not allowed for this token'}})
OK = (200, {'choices': [{'message': {'role': 'assistant', 'content': '收到啦'}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 3}})


def png(width):
    out = io.BytesIO()
    Image.new('RGBA', (width, 512), 'red').save(out, 'PNG')
    return 'data:image/png;base64,' + base64.b64encode(out.getvalue()).decode()


@pytest.fixture
def turn(tmp_path, monkeypatch):
    store, settings = Store(tmp_path), Settings(tmp_path)
    config = settings.update({
        'model': {'base_url': 'https://fixture.invalid/v1', 'model': 'fixture', 'vision': True},
        'onebot': {'enabled': True, 'chat_policy': 'blacklist', 'access_token': 'fixture-onebot-token'},
        'memory': {'organization_enabled': False}, 'stickers': {'enabled': False}}, dry_run=True)
    settings.get = lambda: deepcopy(config)
    store.upsert_scope({'id': SCOPE, 'auto_memory': False, 'plan_enabled': False, 'merge_window_ms': 0})
    answers, seen = [], []
    client = httpx.AsyncClient

    def handler(request):
        seen.append(json.loads(request.content)['messages'])
        status, body = answers.pop(0)
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(httpx, 'AsyncClient', lambda *a, **kw: client(*a, transport=httpx.MockTransport(handler), **kw))
    chat = ChatService(store, settings, Provider(settings, store))

    def send(*responses, pictures=True, metadata=None):
        answers.extend(responses)
        return asyncio.run(chat.respond(SCOPE, '101', '看看这个', images=[png(2048)] if pictures else [],
                                        metadata=metadata))

    def events():
        return [e['details'] for e in store.list_events() if e['kind'] == 'image_blocked']

    try:
        yield send, seen, events, chat
    finally:
        store.close()


@pytest.mark.parametrize('status,page', [(403, PAGE), (413, '  <!DOCTYPE HTML><HTML>Too large</HTML>')])
def test_reencoded_reply(turn, status, page):
    send, seen, events, _ = turn
    assert send((status, page), OK)['reply'] == '收到啦'
    assert len(seen) == 2
    assert seen[0][-1]['content'][1]['image_url']['url'].startswith('data:image/png;')
    url = seen[1][-1]['content'][1]['image_url']['url']
    assert url.startswith('data:image/jpeg;base64,')
    with Image.open(io.BytesIO(base64.b64decode(url.split(',')[1]))) as picture:
        assert (picture.format, picture.mode, picture.size) == ('JPEG', 'RGB', (1024, 256))
    assert events() == [dict(scope_id=SCOPE, count=1, status=status, step='reencoded')]


def test_drop_includes_references(turn, monkeypatch):
    send, seen, events, chat = turn
    quoted = chat.store.add_message(SCOPE, '101', 'user', '之前的图', images=[png(64)])
    metadata = {'reply_to_source_id': quoted['id'], 'reply_to_image_count': 1}
    reference = png(32)
    monkeypatch.setattr(chat.extensions, 'turn_context', lambda turn: ([], [reference]))
    assert send((403, PAGE), (403, PAGE), OK, metadata=metadata)['reply'] == '收到啦'
    assert len(seen) == 3
    assert seen[1][-1]['content'][2]['image_url']['url'].startswith('data:image/jpeg;')
    assert seen[1][-1]['content'][-1]['image_url']['url'] == reference
    assert all(isinstance(m['content'], str) for m in seen[2])
    text = seen[2][-1]['content']
    assert all(s in text for s in ('看看这个', '2 张图片未能送达', '不要描述或猜测', '重新发送'))
    assert '参考图' not in text and '附在本条最后' not in text
    assert events() == [dict(scope_id=SCOPE, count=2, status=403, step='dropped')]


@pytest.mark.parametrize('response,pictures', [(DENIED, True), ((403, PAGE), False),
                                               ((403, {'error': {'message': PAGE}}), True)])
def test_no_retry(turn, response, pictures):
    send, seen, events, _ = turn
    with pytest.raises(ProviderError) as caught:
        send(response, pictures=pictures)
    assert caught.value.status_code == 403 and not caught.value.gateway_page
    assert len(seen) == 1 and not events()


@pytest.mark.parametrize('responses', [[(403, PAGE), DENIED], [(403, PAGE)] * 3])
def test_failure_stops_and_records_once(turn, responses):
    send, seen, events, _ = turn
    with pytest.raises(ProviderError) as caught:
        send(*responses)
    assert caught.value.status_code == 403 and len(seen) == len(responses)
    assert events() == [dict(scope_id=SCOPE, count=1, status=403, step='failed')]
