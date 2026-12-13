"""Merging each person's fragmentary memories (memory_consolidation.py). Local fakes only."""
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from shiori import memory_consolidation
from shiori.chat import ChatService
from shiori.db import Store
from shiori.settings import DEFAULTS, resolve_model

PRIVATE = 'qq:private:42'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


class Settings:
    def __init__(self):
        self.data = deepcopy(DEFAULTS)
        self.data['model'].update(base_url='https://fixture.invalid/v1', model='fixture')

    def get(self):
        return deepcopy(self.data)


class Model:
    def __init__(self, reply):
        self.reply, self.calls, self.during = reply, [], None

    async def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.during:
            self.during()
        return {'content': self.reply if isinstance(self.reply, str) else json.dumps(self.reply, ensure_ascii=False),
                'tool_calls': [], 'usage': {}}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_consolidation, 'MIN_GROUP', 4)
    later = datetime.now(timezone.utc) + timedelta(days=40)
    monkeypatch.setattr(memory_consolidation, '_now', lambda: later)       # everything written now is 40 days old
    store = Store(tmp_path)
    model = Model([])
    chat = ChatService(store, Settings(), model)
    yield store, chat, model
    store.close()


def fragments(store, texts, user='42', scope=PRIVATE, **extra):
    return [store.create_memory({'scope_id': scope, 'user_id': user, 'kind': 'fact', 'content': text, 'visibility': 'private', **extra})
            for text in texts]


TEXTS = ['小林摸了栗子的头', '小林又摸了栗子的头', '小林与佐藤栞刚成为男女朋友', '小林说想吃面包', '小林打了个哈欠']


def test_only_old_plain_fragments_of_one_person_are_grouped(runtime):
    store, chat, model = runtime
    fragments(store, TEXTS)
    fragments(store, ['置顶的一条'], pinned=True)
    fragments(store, ['有期限的一条'], valid_to='2099-01-01T00:00:00Z')
    fragments(store, ['别人说的'] * 3, user='7')                                     # three: not worth a run
    store.create_memory({'scope_id': PRIVATE, 'user_id': '42', 'kind': 'preference', 'property': 'preferred_name',
                         'content': '希望被称呼为：汉娜', 'visibility': 'private'})
    groups = chat.memory_consolidation.groups()
    assert [(key[:2], len(items)) for key, items in groups] == [((PRIVATE, '42'), 5)]
    assert chat.memory_consolidation.groups('qq:private:other') == []
    # It runs on the memory model.
    config = deepcopy(DEFAULTS)
    config['routing'] = {'memory': 'memory-model'}
    config['providers'] = [{'id': 'memory-model', 'model': 'm', 'base_url': 'https://m.invalid/v1', 'enabled': True}]
    assert resolve_model(config, 'memory_consolidation')['id'] == 'memory-model'


@pytest.mark.anyio
async def test_a_run_merges_archives_and_can_be_reverted(runtime):
    store, chat, model = runtime
    originals = fragments(store, TEXTS)
    model.reply = [{'kind': 'fact', 'content': '小林常摸栗子的头', 'importance': 0.4, 'from': [0, 1]},
                   {'kind': 'fact', 'content': '小林与佐藤栞在交往，是男女朋友', 'importance': 0.9, 'from': [2]},
                   {'kind': 'fact', 'content': '', 'from': [3]}, {'kind': 'event', 'content': '不收', 'from': [3]}]
    preview = chat.memory_consolidation.preview(PRIVATE)
    assert preview['sample'] == TEXTS[:3] and preview['fragments'] == 5
    state = chat.memory_consolidation.start(PRIVATE)
    assert state['status'] == 'running' and state['fragments'] == 5 and state['chunks'] == 1
    await chat.memory_consolidation._task
    state = chat.memory_consolidation.state
    assert state['status'] == 'done' and state['created'] == 2 and state['archived'] == 5
    report = chat.memory_consolidation.preview(PRIVATE)
    assert report['signature'] != preview['signature']
    assert report['runs'][0]['comparisons'][0]['before'] == TEXTS[:2]
    messages, kwargs = model.calls[-1]
    assert kwargs['purpose'] == 'memory_consolidation'
    assert [m['text'] for m in json.loads(messages[1]['content'])['记忆']] == TEXTS
    active = store.list_memories(scope_id=PRIVATE, status='active')
    assert sorted(m['content'] for m in active) == ['小林与佐藤栞在交往，是男女朋友', '小林常摸栗子的头']
    couple = next(m for m in active if '交往' in m['content'])
    assert couple['importance'] == 0.9 and couple['consolidated_from'] == [originals[2]['id']]
    archived = store.list_memories(scope_id=PRIVATE, status='archived')
    assert len(archived) == 5 and all(m['consolidation_id'] == state['run_id'] for m in archived)   # the trivia too
    result = chat.memory_consolidation.revert(state['run_id'])
    assert result == {'run_id': state['run_id'], 'restored': 5, 'archived': 2}
    assert sorted(m['content'] for m in store.list_memories(scope_id=PRIVATE, status='active')) == sorted(TEXTS)
    with pytest.raises(ValueError, match='没有找到'):
        chat.memory_consolidation.revert('consolidation-nothing')


@pytest.mark.anyio
async def test_a_doubtful_reply_or_a_change_meanwhile_leaves_memories_alone(runtime, monkeypatch):
    store, chat, model = runtime
    originals = fragments(store, TEXTS + ['小林去上学了'])
    for reply in ([], [{'kind': 'fact', 'content': '只合并了一条', 'from': [0]}], '不是 JSON'):     # nothing, 1 of 6, broken
        model.reply = reply
        chat.memory_consolidation.start()
        await chat.memory_consolidation._task
        assert len(store.list_memories(scope_id=PRIVATE, status='active')) == 6
    assert chat.memory_consolidation.state['errors'] == 1                             # the broken one is logged
    # An original edited during the model call stays as it is.
    model.reply = [{'kind': 'fact', 'content': '小林常摸栗子的头', 'from': [0, 1, 2, 3, 4, 5]}]
    model.during = lambda: store.update_memory(originals[4]['id'], {'content': '小林打了个大哈欠'})
    chat.memory_consolidation.start()
    await chat.memory_consolidation._task
    active = sorted(m['content'] for m in store.list_memories(scope_id=PRIVATE, status='active'))
    assert active == sorted(TEXTS[:4] + ['小林打了个大哈欠', '小林去上学了'])
    assert chat.memory_consolidation.state['created'] == 0
    # Paused: nothing starts.
    chat.settings.data['paused'] = True
    with pytest.raises(ValueError, match='暂停'):
        chat.memory_consolidation.start()


@pytest.mark.anyio
async def test_a_chunk_the_model_cannot_finish_is_merged_as_two_halves(runtime, monkeypatch):
    # 2026-12-06 trial on the server: one of seven 300-fragment chunks ran past the output allowance.
    from shiori.provider import ProviderOutputBudgetError
    store, chat, model = runtime
    monkeypatch.setattr(memory_consolidation, 'SPLIT_MIN', 4)
    fragments(store, [f'小林第{i}次摸了栗子的头' for i in range(10)])
    seen = []

    async def complete(messages, **kwargs):
        material = json.loads(messages[1]['content'])['记忆']
        seen.append(len(material))
        if len(material) > 5:
            raise ProviderOutputBudgetError()
        return {'content': json.dumps([{'kind': 'fact', 'content': '小林常摸栗子的头', 'from': list(range(len(material)))}],
                                      ensure_ascii=False), 'tool_calls': [], 'usage': {}}
    model.complete = complete
    chat.memory_consolidation.start()
    await chat.memory_consolidation._task
    state = chat.memory_consolidation.state
    assert seen == [10, 5, 5]
    assert (state['status'], state['chunks'], state['done'], state['created'], state['archived'], state['errors']) == ('done', 2, 2, 2, 10, 0)


def test_the_owner_starts_and_reverts_it_through_the_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from shiori.api import create_app
    from auth_helpers import password_login
    monkeypatch.setattr(memory_consolidation, 'MIN_GROUP', 4)
    later = datetime.now(timezone.utc) + timedelta(days=40)
    monkeypatch.setattr(memory_consolidation, '_now', lambda: later)
    app = create_app(tmp_path / 'api', start_workers=False)
    with TestClient(app) as client:
        password_login(client, app)
        fragments(app.state.store, TEXTS)
        state = client.get('/api/memory/consolidation').json()
        assert state['status'] == 'idle' and state['eligible'] == {'people': 1, 'fragments': 5}
        app.state.chat.provider = Model([{'kind': 'fact', 'content': '小林常摸栗子的头', 'from': [0, 1, 2, 3, 4]}])
        started = client.post('/api/memory/consolidation', json={})
        assert started.status_code == 200, started.text
        assert started.json()['status'] == 'running'
        assert client.post('/api/memory/consolidation/revert', json={'run_id': 'x'}).status_code == 400
        assert client.post('/api/memory/consolidation', json={'scope_id': 'qq:private:none'}).status_code == 400
