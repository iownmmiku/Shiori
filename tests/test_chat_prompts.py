"""Group-chat and private-chat prompts per persona, and a chat's own addition. Local fakes only."""
from copy import deepcopy

import pytest

from shiori.chat import ChatService
from shiori.chat_prompts import (DEFAULT_GROUP_PROMPT, DEFAULT_PRIVATE_PROMPT, chat_scene, scene_block,
                                 scene_prompt)
from shiori.db import Store
from shiori.settings import DEFAULTS

GROUP, PRIVATE, WEB = 'qq:group:404', 'qq:private:42', 'web:default'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def test_the_scene_follows_the_chat():
    assert chat_scene(GROUP) == chat_scene('qqofficial:group:abc') == 'group'
    assert chat_scene(PRIVATE) == chat_scene('qqofficial:private:abc') == 'private'
    assert chat_scene(WEB) is None and chat_scene('') is None and chat_scene(None) is None


def test_a_persona_uses_its_own_text_the_default_or_none():
    assert scene_prompt({}, 'group') == DEFAULT_GROUP_PROMPT and scene_prompt(None, 'private') == DEFAULT_PRIVATE_PROMPT
    assert scene_prompt({'group_prompt': None}, 'group') == DEFAULT_GROUP_PROMPT
    assert scene_prompt({'group_prompt': '  群里多开玩笑  '}, 'group') == '群里多开玩笑'
    assert scene_prompt({'private_prompt': ''}, 'private') == '' and scene_prompt({}, None) == ''
    assert scene_block({}, {'id': GROUP}) == '\n【群聊提示词】' + DEFAULT_GROUP_PROMPT
    assert scene_block({'private_prompt': ''}, {'id': PRIVATE, 'extra_prompt': ' 叫他老王 '}) == '\n【本会话补充】叫他老王'
    assert scene_block({}, {'id': WEB, 'extra_prompt': '不会用到'}) == ''


class Settings:
    def __init__(self):
        self.data = deepcopy(DEFAULTS)
        self.data['model'].update(base_url='https://fixture.invalid/v1', model='fixture')

    def get(self):
        return deepcopy(self.data)


class Model:
    async def complete(self, messages, **kwargs):
        return {'content': '好', 'tool_calls': [], 'usage': {}}


def opening(chat, store, scope_id):
    return chat._context(store.get_scope(scope_id), '42', '在吗', [], [], [], 'current', {}, history=[], group_request=None)[0]['content']


@pytest.mark.anyio
async def test_the_reply_prompt_gets_the_scene_text_after_the_persona(tmp_path):
    store, settings = Store(tmp_path), Settings()
    chat = ChatService(store, settings, Model())
    try:
        for scope_id in (GROUP, PRIVATE, WEB):
            store.upsert_scope({'id': scope_id})
        persona = store.get_persona(store.get_scope(GROUP).get('persona_id', 'default'))
        group, private, web = (opening(chat, store, s) for s in (GROUP, PRIVATE, WEB))
        assert '【群聊提示词】' + DEFAULT_GROUP_PROMPT in group and '私聊提示词' not in group
        assert '【私聊提示词】' + DEFAULT_PRIVATE_PROMPT in private and '群聊提示词' not in private
        assert '群聊提示词' not in web and '私聊提示词' not in web
        assert group.index(persona['system_prompt'][:20]) < group.index('【群聊提示词】') < group.index('保持自然简洁')
        assert opening(chat, store, GROUP) == group                          # the same every turn (prompt cache)
        store.save_persona(dict(persona, group_prompt='这个群里可以多开玩笑。', private_prompt=''))
        store.upsert_scope({'id': GROUP, 'extra_prompt': '这个群大多在聊明日方舟。'})
        group, private = opening(chat, store, GROUP), opening(chat, store, PRIVATE)
        assert '【群聊提示词】这个群里可以多开玩笑。\n【本会话补充】这个群大多在聊明日方舟。' in group
        assert DEFAULT_GROUP_PROMPT not in group and '私聊提示词' not in private
    finally:
        await chat.close()
        store.close()


def test_the_texts_are_checked(tmp_path):
    store = Store(tmp_path)
    try:
        persona = store.get_persona('default')
        for good in ('', 'x' * 2000, None):
            store.save_persona(dict(persona, group_prompt=good, private_prompt=good))
        for bad in ('x' * 2001, 5, ['x']):
            with pytest.raises(ValueError, match='群聊和私聊提示词'):
                store.save_persona(dict(persona, private_prompt=bad))
        assert store.upsert_scope({'id': GROUP})['extra_prompt'] == ''
        assert store.upsert_scope({'id': GROUP, 'extra_prompt': 'x' * 1000})['extra_prompt'] == 'x' * 1000
        for bad in ('x' * 1001, None, 3):
            with pytest.raises(ValueError, match='本会话补充'):
                store.upsert_scope({'id': GROUP, 'extra_prompt': bad})
    finally:
        store.close()


def test_the_pages_save_them_through_the_api(tmp_path):
    from fastapi.testclient import TestClient
    from shiori.api import create_app
    from auth_helpers import password_login
    app = create_app(tmp_path / 'api', start_workers=False)
    with TestClient(app) as client:
        password_login(client, app)
        boot = client.get('/api/bootstrap').json()
        assert boot['chat_prompt_defaults'] == {'group': DEFAULT_GROUP_PROMPT, 'private': DEFAULT_PRIVATE_PROMPT}
        persona = boot['personas'][0]
        saved = client.put('/api/personas/' + persona['id'], json={'group_prompt': '群里短一点', 'private_prompt': ''})
        assert saved.status_code == 200, saved.text
        stored = next(p for p in client.get('/api/personas').json() if p['id'] == persona['id'])
        assert stored['group_prompt'] == '群里短一点' and stored['private_prompt'] == ''
        assert client.put('/api/personas/' + persona['id'], json={'group_prompt': 'x' * 2001}).status_code == 400
        scope = client.put('/api/scopes/' + GROUP, json={'extra_prompt': '这个群大多在聊明日方舟。'})
        assert scope.status_code == 200 and scope.json()['extra_prompt'] == '这个群大多在聊明日方舟。'
        assert client.put('/api/scopes/' + GROUP, json={'extra_prompt': 'x' * 1001}).status_code == 400
