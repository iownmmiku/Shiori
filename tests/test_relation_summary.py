"""The current relation of a QQ private chat (relation_summary.py): the daily summary, the owner's
edits, the reply prompt and the chat settings API. Local fakes only."""
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from shiori import db, relation_summary
from shiori.chat import ChatService
from shiori.db import Store
from shiori.relation_summary import MIN_NEW_MESSAGES, relation_block
from shiori.settings import DEFAULTS, resolve_model

PRIVATE, GROUP, WEB = 'qq:private:42', 'qq:group:404', 'web:default'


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
    def __init__(self, reply='你们是恋人，从八月开始交往。'):
        self.reply, self.calls, self.during = reply, [], None

    async def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.during:
            self.during()
        return {'content': self.reply, 'tool_calls': [], 'usage': {}}


def talk(store, count, text='想你了'):
    for index in range(count):
        store.add_message(PRIVATE, '42', 'user', f'{text}{index}')
        store.add_message(PRIVATE, '42', 'assistant', f'……笨蛋{index}')


def material(model):
    return json.loads(model.calls[-1][0][1]['content'])


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    # The instant model can start the next talk on the summary cursor's clock tick.
    last = datetime.now(timezone.utc)

    def increasing_now():
        nonlocal last
        last = max(datetime.now(timezone.utc), last + timedelta(microseconds=1))
        return last.isoformat(timespec='microseconds').replace('+00:00', 'Z')

    monkeypatch.setattr(db, 'utc_now', increasing_now)
    store, model = Store(tmp_path), Model()
    chat = ChatService(store, Settings(), model)
    store.upsert_scope({'id': PRIVATE})
    yield store, chat, model
    store.close()


def test_the_block_is_only_for_qq_private_chats():
    assert relation_block({'id': PRIVATE, 'relation_summary': ' 你们是恋人 '}).startswith('\n【你们现在的关系】你们是恋人\n')
    assert relation_block({'id': PRIVATE, 'relation_summary': ''}) == ''
    assert relation_block({'id': GROUP, 'relation_summary': '不会用到'}) == relation_block({'id': WEB, 'relation_summary': 'x'}) == ''
    # It runs on the memory model, which is the no-thinking one on the server.
    config = deepcopy(DEFAULTS)
    config['routing'] = {'memory': 'memory-model'}
    config['providers'] = [{'id': 'memory-model', 'model': 'm', 'base_url': 'https://m.invalid/v1', 'enabled': True}]
    assert resolve_model(config, 'relation_summary')['id'] == 'memory-model'


@pytest.mark.anyio
async def test_the_daily_update_writes_the_relation_once_a_day(runtime, monkeypatch):
    store, chat, model = runtime
    summaries = chat.relation_summaries
    store.create_memory({'scope_id': PRIVATE, 'user_id': '42', 'kind': 'fact', 'content': '小林与佐藤栞刚成为男女朋友', 'visibility': 'private'})
    store.create_memory({'scope_id': PRIVATE, 'user_id': '42', 'kind': 'fact', 'content': '她喜欢吃面包', 'visibility': 'private'})
    talk(store, MIN_NEW_MESSAGES - 1)
    assert not summaries.due(store.get_scope(PRIVATE))                       # not enough to go on yet
    talk(store, 1)
    assert summaries.due(store.get_scope(PRIVATE))
    await summaries.run_due()
    scope = store.get_scope(PRIVATE)
    assert scope['relation_summary'] == '你们是恋人，从八月开始交往。' and scope['relation_summary_by'] == 'auto'
    assert scope['relation_summary_through'] and scope['relation_summary_run_at']
    messages, kwargs = model.calls[-1]
    assert kwargs['purpose'] == 'relation_summary' and kwargs['scope_id'] == PRIVATE
    sent = material(model)
    assert sent['现有描述'] == '（还没有）'
    assert [m['text'] for m in sent['记忆']] == ['小林与佐藤栞刚成为男女朋友']   # only memories about the relationship
    assert len(sent['聊天（按时间先后）']) == 2 * MIN_NEW_MESSAGES and sent['聊天（按时间先后）'][0] == {
        'time': sent['聊天（按时间先后）'][0]['time'], 'who': '对方', 'text': '想你了0'}
    # Once a day, even with more to read.
    talk(store, MIN_NEW_MESSAGES)
    assert not summaries.due(store.get_scope(PRIVATE))
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    monkeypatch.setattr(relation_summary, '_now', lambda: tomorrow)
    assert summaries.due(store.get_scope(PRIVATE))
    model.reply = '你们是恋人，最近天天黏在一起。'
    await summaries.run_due()
    assert store.get_scope(PRIVATE)['relation_summary'] == '你们是恋人，最近天天黏在一起。'
    sent = material(model)
    assert sent['现有描述'] == '你们是恋人，从八月开始交往。'                       # the last text is the base
    assert len(sent['聊天（按时间先后）']) == 2 * MIN_NEW_MESSAGES                # only what came after the last update
    assert [e for e in store.list_events() if e['kind'] == 'relation_summary']


@pytest.mark.anyio
async def test_the_owner_text_is_kept_and_wins_a_race(runtime):
    store, chat, model = runtime
    talk(store, 2)
    store.upsert_scope({'id': PRIVATE, 'relation_summary': '已经在交往（8 月起）', 'relation_summary_by': 'manual'})
    model.during = lambda: store.upsert_scope({'id': PRIVATE, 'relation_summary': '男女朋友', 'relation_summary_by': 'manual'})
    saved = await chat.relation_summaries.summarize(PRIVATE)                   # the button: no daily minimum
    assert material(model)['现有描述'] == '已经在交往（8 月起）'
    assert saved['relation_summary'] == '男女朋友' and saved['relation_summary_by'] == 'manual'


@pytest.mark.anyio
async def test_groups_quiet_chats_and_chats_without_automatic_memory_are_left_alone(runtime):
    store, chat, model = runtime
    summaries = chat.relation_summaries
    talk(store, MIN_NEW_MESSAGES)
    store.upsert_scope({'id': GROUP})
    for _ in range(MIN_NEW_MESSAGES):
        store.add_message(GROUP, '7', 'user', '群里的话')
    assert not summaries.due(store.get_scope(GROUP))
    with pytest.raises(ValueError, match='只有 QQ 私聊'):
        await summaries.summarize(GROUP)
    store.upsert_scope({'id': PRIVATE, 'auto_memory': False})
    await summaries.run_due()
    assert not model.calls
    store.upsert_scope({'id': PRIVATE, 'auto_memory': True})
    chat.settings.data['paused'] = True
    await summaries.run_due()
    assert not model.calls


@pytest.mark.anyio
async def test_the_reply_prompt_of_that_private_chat_gets_it(runtime):
    store, chat, model = runtime
    store.upsert_scope({'id': PRIVATE, 'relation_summary': '你们是恋人'})
    store.upsert_scope({'id': GROUP})
    ask = lambda scope_id: chat._context(store.get_scope(scope_id), '42', '在吗', [], [], [], 'current', {}, history=[], group_request=None)[0]['content']
    assert '【你们现在的关系】你们是恋人' in ask(PRIVATE)
    assert '你们现在的关系' not in ask(GROUP)


def test_the_chat_settings_save_the_owner_text(tmp_path):
    from fastapi.testclient import TestClient
    from shiori.api import create_app
    from auth_helpers import password_login
    app = create_app(tmp_path / 'api', start_workers=False)
    with TestClient(app) as client:
        password_login(client, app)
        saved = client.put('/api/scopes/' + PRIVATE, json={'relation_summary': ' 已经在交往 ', 'relation_summary_by': 'auto',
                                                           'relation_summary_run_at': '2099-01-01T00:00:00Z'})
        assert saved.status_code == 200, saved.text
        scope = saved.json()
        assert scope['relation_summary'] == '已经在交往' and scope['relation_summary_by'] == 'manual'
        assert scope['relation_summary_at'] and 'relation_summary_run_at' not in scope    # the service's own fields
        assert client.put('/api/scopes/' + GROUP, json={'relation_summary': '群里没有'}).status_code == 400
        assert client.put('/api/scopes/' + PRIVATE, json={'relation_summary': '长' * 301}).status_code == 400

        model = Model('你们是恋人。')
        app.state.chat.provider = model
        app.state.store.add_message(PRIVATE, '42', 'user', '我们是情侣吧')
        summarized = client.post(f'/api/scopes/{PRIVATE}/relation-summary')
        assert summarized.status_code == 200, summarized.text
        assert summarized.json()['relation_summary'] == '你们是恋人。' and summarized.json()['relation_summary_by'] == 'auto'
        assert client.post(f'/api/scopes/{GROUP}/relation-summary').status_code == 400
