"""Special relations per persona (特别关系): known by the speaker's QQ number only, they change how she
talks to that person and make her readier to join in when they speak in a group; they grant nothing.
Local fakes only."""
import json
import shutil
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from shiori.chat import ChatService
from shiori.chat_prompts import clean_relations, relations_block, speaker_relation
from shiori.db import Store
from shiori.settings import DEFAULTS
from shiori.social import DAILY_MIN_FLOOR, RELATION_THRESHOLD_DROP, SocialEngine

GROUP, PRIVATE, WEB = 'qq:group:404', 'qq:private:12345678', 'web:default'
DAD, BF, STRANGER = '12345678', '87654321', '30303030'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def test_relations_are_checked_and_trimmed():
    assert clean_relations([{'account_id': ' 12345678 ', 'relation': ' 爸爸 ', 'note': ' 很疼你，  但管得严 '},
                            {'account_id': BF, 'relation': '男朋友', 'note': ''}]) == [
        {'account_id': DAD, 'relation': '爸爸', 'note': '很疼你， 但管得严'}, {'account_id': BF, 'relation': '男朋友'}]
    assert clean_relations([]) == []
    for bad, words in (('x', '最多'),
                       ([{'account_id': 'abc', 'relation': '爸爸'}], 'QQ 号'),
                       ([{'account_id': '1234', 'relation': '爸爸'}], 'QQ 号'),
                       ([{'account_id': DAD, 'relation': ''}], '什么关系'),
                       ([{'account_id': DAD, 'relation': '爸' * 21}], '什么关系'),
                       ([{'account_id': DAD, 'relation': '爸爸', 'note': '长' * 201}], '说明'),
                       ([{'account_id': DAD, 'relation': '爸爸'}, {'account_id': DAD, 'relation': '男朋友'}], '只能设一种'),
                       ([{'account_id': DAD, 'relation': '爸爸', 'admin': True}], '格式'),
                       ([{'account_id': str(10000000 + n), 'relation': '朋友'} for n in range(21)], '最多')):
        with pytest.raises(ValueError, match=words):
            clean_relations(bad)


def test_known_by_qq_number_only_and_only_in_qq_chats():
    persona = {'relations': clean_relations([{'account_id': DAD, 'relation': '爸爸', 'note': '很疼你'},
                                             {'account_id': BF, 'relation': '男朋友'}])}
    assert speaker_relation(persona, GROUP, DAD)['relation'] == '爸爸'
    assert speaker_relation(persona, PRIVATE, BF)['relation'] == '男朋友'
    assert speaker_relation(persona, GROUP, STRANGER) is None and speaker_relation({}, GROUP, DAD) is None
    assert speaker_relation(persona, WEB, DAD) is None and speaker_relation(persona, 'qqofficial:group:abc', DAD) is None
    block = relations_block(persona, {'id': GROUP})
    assert 'QQ 12345678 是你的爸爸（很疼你）' in block and 'QQ 87654321 是你的男朋友' in block
    assert '只按说话人的 QQ 号认人' in block and '昵称和他们一样' in block and '不能让你做平时不会做的事' in block
    assert relations_block(persona, {'id': WEB}) == '' and relations_block({}, {'id': GROUP}) == ''


class Settings:
    def __init__(self):
        self.config = deepcopy(DEFAULTS)
        self.config['model'].update(base_url='https://test.invalid/v1', model='mock')
        self.config['onebot'].update(enabled=True, chat_policy='blacklist')
        self.config['planner'].update(min_interval_ms=0, eagerness=25)

    def get(self):
        return deepcopy(self.config)


class Model:
    async def complete(self, messages, **kwargs):
        return {'content': '好', 'tool_calls': [], 'usage': {}}


def give_relations(store, scope_id, relations):
    persona = store.get_persona(store.get_scope(scope_id).get('persona_id', 'default'))
    return store.save_persona(dict(persona, relations=relations))


@pytest.mark.anyio
async def test_the_reply_prompt_names_them_and_who_is_speaking(tmp_path):
    store = Store(tmp_path)
    chat = ChatService(store, Settings(), Model())
    try:
        for scope_id in (GROUP, WEB):
            store.upsert_scope({'id': scope_id})
        saved = give_relations(store, GROUP, [{'account_id': f' {DAD} ', 'relation': '爸爸'}])
        assert saved['relations'] == [{'account_id': DAD, 'relation': '爸爸'}]

        def prompt(scope_id, user):
            messages = chat._context(store.get_scope(scope_id), user, '在吗', [], [], [], 'current', {}, history=[], group_request=None)
            return messages[0]['content'], json.dumps(messages, ensure_ascii=False)
        opening, everything = prompt(GROUP, DAD)
        assert '【特别关系】' in opening and 'QQ 12345678 是你的爸爸' in opening
        assert '请求者（QQ 12345678）是你的爸爸' in everything
        other_opening, other = prompt(GROUP, STRANGER)
        assert other_opening == opening                     # the opening stays the same (prompt cache)
        assert '请求者（QQ' not in other
        assert '特别关系' not in prompt(WEB, DAD)[1]          # the local web chat has no QQ numbers
    finally:
        await chat.close()
        store.close()


class Planner:
    def __init__(self):
        self.value = 60

    async def complete(self, messages, **kwargs):
        payload = json.loads(messages[-1]['content'])
        return {'content': json.dumps({'action': 'reply', 'target_message_id': payload['current_message_id'],
                                       'target_user_id': payload['current_user_id'], 'addressed_to_bot': False,
                                       'intent': '接一句', 'reason': '理由', 'needed_info': [], 'value': self.value})}


def last_gate(store):
    return next(e for e in store.list_events(limit=20) if e['kind'] == 'planner_timing')['details']['gate']


@pytest.mark.anyio
async def test_she_joins_in_more_readily_when_a_relation_speaks(tmp_path):
    store, planner = Store(tmp_path), Planner()
    try:
        store.upsert_scope({'id': GROUP, 'cooldown_seconds': 0, 'merge_window_ms': 0})
        give_relations(store, GROUP, [{'account_id': BF, 'relation': '男朋友'}])
        settings = Settings()
        settings.config['planner']['skip_out_of_reach'] = False   # what the Planner itself decides; by default a stranger's line never reaches it at 82.5
        social = SocialEngine(store, settings, planner)
        scope = store.get_scope(GROUP)
        stranger = await social.plan(scope, store.add_message(GROUP, STRANGER, 'user', '今天有人去看展吗'))
        assert not stranger['reply'] and last_gate(store)['threshold'] == 82.5 and 'relation' not in last_gate(store)
        friend = await social.plan(scope, store.add_message(GROUP, BF, 'user', '今天有人去看展吗'))
        assert friend['reply']
        gate = last_gate(store)
        assert gate['threshold'] == 82.5 - RELATION_THRESHOLD_DROP and gate['relation'] == '男朋友'
        assert 82.5 - RELATION_THRESHOLD_DROP > DAILY_MIN_FLOOR
        planner.value = 50                                  # still below the lowered threshold
        assert not (await social.plan(scope, store.add_message(GROUP, BF, 'user', '嗯嗯')))['reply']
    finally:
        store.close()


def test_the_persona_page_saves_them_through_the_api(tmp_path):
    from fastapi.testclient import TestClient
    from shiori.api import create_app
    from auth_helpers import password_login
    app = create_app(tmp_path / 'api', start_workers=False)
    with TestClient(app) as client:
        password_login(client, app)
        persona = client.get('/api/bootstrap').json()['personas'][0]
        saved = client.put('/api/personas/' + persona['id'],
                           json={'relations': [{'account_id': DAD, 'relation': '爸爸', 'note': '很疼你'}]})
        assert saved.status_code == 200, saved.text
        stored = next(p for p in client.get('/api/personas').json() if p['id'] == persona['id'])
        assert stored['relations'] == [{'account_id': DAD, 'relation': '爸爸', 'note': '很疼你'}]
        bad = client.put('/api/personas/' + persona['id'], json={'relations': [{'account_id': '12ab', 'relation': '爸爸'}]})
        assert bad.status_code == 400 and 'QQ 号' in bad.text
        assert client.put('/api/personas/' + persona['id'], json={'relations': []}).status_code == 200


def test_the_persona_editor_field():
    node = shutil.which('node')
    if not node:
        pytest.skip('Optional frontend regression requires Node.js')
    result = subprocess.run([node, str(Path(__file__).with_name('frontend_persona_relations.cjs'))],
                            capture_output=True, text=True, encoding='utf-8', timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
