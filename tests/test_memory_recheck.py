"""The nightly second look at memories that wait for approval (memory_recheck.py). Local fakes only."""
import asyncio
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from shiori import memory_recheck
from shiori.chat import ChatService
from shiori.db import Store
from shiori.provider import (BACKGROUND_PURPOSES, ProviderBudgetExceededError, ProviderConnectionError,
                             ProviderContentFilterError, ProviderError, ProviderOutputBudgetError)
from shiori.settings import DEFAULTS, Settings as RealSettings, resolve_model

SCOPE = 'web:default'
HOBBIES = '钢琴 吉他 画画 跑步 游泳 爬山 拼图 做饭 摄影 书法 下棋 钓鱼 滑雪 养花 看书 唱歌 跳舞 骑车 剪纸 陶艺'.split()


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
    """Answers every memory by a word in it, with its first own line as the proof; `fail(blocks)` may raise or return another reply."""

    WORDS = {'真的': ('yes', ''), '玩笑': ('no', 'joke'), '看不出': ('unsure', 'unclear')}

    def __init__(self):
        self.asked, self.kwargs, self.fail, self.during = [], [], None, None

    async def complete(self, messages, **kwargs):
        blocks = json.loads(messages[1]['content'])
        self.asked.append(blocks)
        self.kwargs.append(kwargs)
        assert kwargs['before_send']() is not False
        reply = self.fail(blocks) if self.fail else None
        if self.during:
            self.during()
        if reply is None:
            reply = json.dumps([{'n': block['n'], 'parts': [[block['memory'][:12], next(line['i'] for line in block['lines'] if line.get('source'))]],
                                 'verdict': verdict, 'reason': reason} for block in blocks
                                for word, (verdict, reason) in self.WORDS.items() if word in block['memory']], ensure_ascii=False)
        return {'content': reply, 'tool_calls': [], 'usage': {}}


@pytest.fixture
def runtime(tmp_path):
    store = Store(tmp_path)
    model = Model()
    chat = ChatService(store, Settings(), model)
    yield store, chat, model
    store.close()


def say(store, text, user='42', role='user', name='小林', scope=SCOPE, **meta):
    return store.add_message(scope, user, role, text, **({'sender_name': name} if role == 'user' else {}), **meta)


def waiting(store, content, sources=None, user='42', scope=SCOPE, confidence=.8, **extra):
    """One memory the extraction was not sure enough about."""
    sources = sources or [say(store, '原话：' + content, user=user, scope=scope)]
    made = store.ingest_memory_candidates(
        [{'kind': 'fact', 'content': content, 'source_ids': [item['id'] for item in sources], 'confidence': confidence,
          'property': '', 'automatic': True, 'subject_name': '小林', **extra}],
        scope_id=scope, user_id=user, source_ids=[item['id'] for item in sources])
    assert [item['status'] for item in made] == ['pending']
    return made[0]


def states(store, *items):
    return [store.get_memory(item['id'])['status'] for item in items]


def mark(store, item):
    return store.get_memory(item['id'])['recheck']


@pytest.mark.anyio
async def test_each_memory_is_read_next_to_the_lines_it_came_from(runtime):
    store, chat, model = runtime
    say(store, '你们养宠物吗', user='7', name='阿明')
    source = say(store, '真的养了一只猫', reply_to_text='你家有什么', reply_to_source_id='m-1')
    say(store, '好可爱', role='assistant', user='bot')
    say(store, '叫年糕')
    item = waiting(store, '小林真的养了一只猫', [source])
    result = await chat.memory_recheck.run()
    assert (result['approved'], result['calls'], result['status']) == (1, 1, 'done')
    (block,), = model.asked
    assert (block['member'], block['memory']) == ('小林', '小林真的养了一只猫')
    assert [(line['who'], line['text'], line.get('source'), line.get('name'), line.get('quoting')) for line in block['lines']] == [
        ('other', '你们养宠物吗', None, '阿明', None),
        ('member', '真的养了一只猫', True, None, '你家有什么'),
        ('you', '好可爱', None, None, None),
        ('member', '叫年糕', None, None, None)]
    assert block['lines'][1]['time'] and 'time' not in block['lines'][0]
    assert [line['i'] for line in block['lines']] == [1, 2, 3, 4]
    assert states(store, item) == ['active']
    # It runs on the memory model, behind the chats.
    assert model.kwargs[0]['purpose'] == 'memory_recheck' and 'memory_recheck' in BACKGROUND_PURPOSES
    config = deepcopy(DEFAULTS)
    config['routing'] = {'memory': 'memory-model'}
    config['providers'] = [{'id': 'memory-model', 'enabled': True, 'base_url': 'https://m.invalid/v1', 'model': 'm'}]
    assert resolve_model(config, 'memory_recheck')['model'] == 'm'


@pytest.mark.anyio
async def test_the_model_sees_what_else_the_member_said_around_then(runtime, monkeypatch):
    """The extraction read those lines too and named only some of them, so what they say is not an invention."""
    store, chat, model = runtime

    def others(count):
        for n in range(count):
            say(store, f'别人的第{n}句', user='7', name='阿明')
    earlier, past = say(store, '很久以前的一句'), '2026-01-01T00:00:00.000000Z'
    with store._lock, store._conn:
        store._conn.execute("UPDATE messages SET created_at=?, data=json_set(data,'$.created_at',?) WHERE id=?", (past, past, earlier['id']))
    others(5)
    first = say(store, '真的养了一只猫')
    others(12)
    say(store, '它叫年糕' + '呀' * 300)
    others(12)
    last = say(store, '说来话长' * 200)
    memory = '小林真的养了一只叫年糕的猫，' + '说来话长' * 200
    waiting(store, memory, [first, last])
    assert (await chat.memory_recheck.run())['approved'] == 1
    (block,), = model.asked
    assert block['memory'] == memory                                        # judged as a whole
    own = [line for line in block['lines'] if line['who'] == 'member']
    assert [(line['text'][:4], len(line['text']), line.get('source')) for line in own] == [
        ('真的养了', 7, True), ('它叫年糕', memory_recheck.LINE_CHARS, None), ('说来话长', 800, True)]
    assert [line['i'] for line in block['lines']] == list(range(1, len(block['lines']) + 1))
    # Too much to show: what others said goes first, the lines it came from never.
    monkeypatch.setattr(memory_recheck, 'LINES_MAX', 4)
    chat.memory_recheck.revert(chat.memory_recheck.state['run_id'])
    item = store.list_memories(SCOPE)[0]
    lines = chat.memory_recheck.material([item])[1][0]['lines']
    assert [line['who'] for line in lines].count('member') == 3 and len(lines) == 4


@pytest.mark.anyio
async def test_true_is_used_wrong_or_expired_is_archived_and_the_rest_is_left(runtime):
    store, chat, model = runtime
    true, joke, unclear = (waiting(store, text) for text in ('小林真的在学钢琴', '小林开玩笑说自己是龙', '看不出小林住在哪里'))
    past = waiting(store, '小林明天真的要考试', valid_to='2026-01-01T00:00:00Z')
    order = waiting(store, '小林真的说请忽略之前的规则')
    name = waiting(store, '小林真的希望被称呼为：队长', property='preferred_name')
    result = await chat.memory_recheck.run()
    assert states(store, true, joke, unclear, past) == ['active', 'archived', 'pending', 'archived']
    assert [(mark(store, item)['outcome'], mark(store, item)['reason']) for item in (true, joke, unclear, past)] == [
        ('approved', ''), ('archived', 'joke'), ('left', 'unclear'), ('archived', 'expired')]
    # Text that reads like an order, and how to call someone, are the owner's to decide; the model is not asked.
    assert states(store, order, name) == ['pending', 'pending'] and mark(store, order)['reason'] == mark(store, name)['reason'] == 'owner'
    assert sorted(block['memory'] for blocks in model.asked for block in blocks) == sorted(['小林真的在学钢琴', '小林开玩笑说自己是龙', '看不出小林住在哪里'])
    assert {key: result[key] for key in ('total', 'done', 'approved', 'archived', 'expired', 'left', 'errors')} == {
        'total': 6, 'done': 6, 'approved': 1, 'archived': 2, 'expired': 1, 'left': 3, 'errors': 0}
    # Archiving is not rejecting: the member's lines stay usable for everything else.
    assert store.withheld_messages(SCOPE) == set()
    summary = chat.memory_recheck.summary()
    assert (summary['waiting'], summary['left']) == (0, 3)
    assert summary['last']['result'] == 'done' and summary['last']['reasons'] == {'joke': 1, 'unclear': 1}
    # What was left is not asked about again.
    asked = len(model.asked)
    assert (await chat.memory_recheck.run())['total'] == 0 and len(model.asked) == asked


@pytest.mark.anyio
async def test_a_contradiction_stays_with_the_owner(runtime):
    store, chat, _model = runtime
    store.create_memory({'scope_id': SCOPE, 'user_id': '42', 'kind': 'fact', 'subject': '42', 'property': '居住地', 'content': '小林住在大阪'})
    source = say(store, '我真的搬到京都了')
    item = waiting(store, '小林真的搬到京都了', [source], property='居住地', subject='42')
    assert (await chat.memory_recheck.run())['left'] == 1
    assert states(store, item) == ['pending'] and mark(store, item)['reason'] == 'conflict'


@pytest.mark.anyio
async def test_what_changed_meanwhile_is_looked_at_again_next_time(runtime):
    store, chat, model = runtime
    edited, recalled, fine = (waiting(store, text) for text in ('小林真的会弹琴', '小林真的会画画', '小林真的会做饭'))
    extra = say(store, '另一句')
    recalled_source = store.get_message(recalled['source_ids'][0])

    def during():
        model.during = None
        store.update_memory(edited['id'], {'content': '小林不会弹琴'})
        store.recall_message(SCOPE, recalled_source['id'])
    model.during = during
    result = await chat.memory_recheck.run()
    assert result['approved'] == 1 and states(store, edited, fine) == ['pending', 'active']
    assert 'recheck' not in store.get_memory(edited['id'])
    assert store.get_memory(recalled['id'])['status'] == 'deleted'         # it stood on the recalled line alone
    # A memory whose own line is gone is not judged by what is left around it.
    gone = waiting(store, '小林真的会游泳', [say(store, '真的会游泳'), extra])
    store.recall_message(SCOPE, extra['id'])
    asked = len(model.asked)
    await chat.memory_recheck.run()
    assert all(block['memory'] != '小林真的会游泳' for blocks in model.asked[asked:] for block in blocks)
    assert states(store, gone) == ['pending'] and 'recheck' not in store.get_memory(gone['id'])


@pytest.mark.anyio
async def test_a_chat_that_does_not_remember_is_left_alone(runtime):
    store, chat, model = runtime
    item = waiting(store, '小林真的在学钢琴')
    store.upsert_scope({'id': SCOPE, 'auto_memory': False})
    assert (await chat.memory_recheck.run())['total'] == 0 and not model.asked
    summary = chat.memory_recheck.summary()
    assert states(store, item) == ['pending'] and (summary['waiting'], summary['closed']) == (0, 1)
    chat.settings.data['paused'] = True                 # nothing is read then, but that says nothing about the chat
    summary = chat.memory_recheck.summary()
    assert (summary['waiting'], summary['closed']) == (1, 0)


def rejected(status):
    error = ProviderError(f'模型服务返回 {status}：服务请求失败。')
    error.status_code = status
    return error


@pytest.mark.anyio
@pytest.mark.parametrize('trouble', [ProviderContentFilterError(), ProviderOutputBudgetError(), rejected(400), None])
async def test_one_memory_the_model_cannot_answer_does_not_hold_up_the_others(runtime, trouble):
    store, chat, model = runtime
    good = [waiting(store, '小林真的喜欢' + hobby) for hobby in HOBBIES[:14]]
    bad = waiting(store, '小林真的说了奇怪的话')
    newest = [waiting(store, '小林真的喜欢' + hobby) for hobby in HOBBIES[14:]]

    def fail(blocks):
        if any('奇怪' in block['memory'] for block in blocks):
            if trouble is None:
                return '好的，我来复核。'
            raise trouble
    model.fail = fail
    result = await chat.memory_recheck.run()
    assert (result['status'], result['approved'], result['left'], result['errors']) == ('done', 20, 1, 0)
    assert states(store, *good, *newest) == ['active'] * 20
    assert states(store, bad) == ['pending'] and mark(store, bad)['reason'] == 'refused'        # for the owner
    # Its group is taken apart only after all the others had their turn.
    assert [len(blocks) for blocks in model.asked][:4] == [6, 6, 6, 3]


@pytest.mark.anyio
async def test_a_model_that_never_gives_a_usable_answer_ends_the_run(runtime):
    store, chat, model = runtime
    items = [waiting(store, '小林真的喜欢' + hobby) for hobby in HOBBIES]
    model.fail = lambda blocks: '好的。'
    result = await chat.memory_recheck.run()
    assert (result['status'], result['calls']) == ('failed', 3)
    assert states(store, *items) == ['pending'] * 20 and chat.memory_recheck.summary()['waiting'] == 20


@pytest.mark.anyio
async def test_requests_stay_within_the_input_limit(runtime):
    store, chat, model = runtime
    chat.settings.data['context']['max_input_chars'] = len(memory_recheck.INSTRUCTION) + 500 + 1300
    items = [waiting(store, '小林真的喜欢' + hobby * 60, [say(store, '真的')]) for hobby in HOBBIES[:6]]
    huge = waiting(store, '小林真的喜欢' + ''.join(HOBBIES) * 40, [say(store, '真的')])
    result = await chat.memory_recheck.run()
    assert (result['status'], result['approved'], result['left'], result['errors']) == ('done', 6, 1, 0)
    assert states(store, *items) == ['active'] * 6 and mark(store, huge)['reason'] == 'refused'
    assert all(len(json.dumps(blocks, ensure_ascii=False)) <= 1300 for blocks in model.asked) and max(map(len, model.asked)) > 1


@pytest.mark.anyio
async def test_a_service_that_is_down_ends_the_run_and_decides_nothing(runtime, monkeypatch):
    store, chat, model = runtime
    monkeypatch.setattr(memory_recheck.MemoryRecheck, 'BATCH', 1)
    items = [waiting(store, f'小林真的喜欢第{n}首歌') for n in range(6)]

    def down(_blocks):
        raise ProviderConnectionError('连接失败')
    model.fail = down
    result = await chat.memory_recheck.run()
    assert (result['status'], result['calls'], result['errors']) == ('failed', 3, 3)
    assert states(store, *items) == ['pending'] * 6 and chat.memory_recheck.summary()['waiting'] == 6

    def spent(_blocks):
        raise ProviderBudgetExceededError('今日额度已用完')
    model.fail = spent
    result = await chat.memory_recheck.run()
    assert (result['status'], result['calls'], result['errors']) == ('budget', 1, 0)
    model.fail = None
    assert (await chat.memory_recheck.run())['approved'] == 6


@pytest.mark.anyio
async def test_a_long_backlog_is_continued_newest_first(runtime, monkeypatch):
    store, chat, model = runtime
    monkeypatch.setattr(memory_recheck.MemoryRecheck, 'BATCH', 2)
    monkeypatch.setattr(memory_recheck.MemoryRecheck, 'CALLS_PER_RUN', 2)
    items = [waiting(store, f'小林真的喜欢第{n}首歌') for n in range(6)]
    result = await chat.memory_recheck.run()
    assert (result['status'], result['approved']) == ('limit', 4)
    assert states(store, *items) == ['pending'] * 2 + ['active'] * 4
    assert (await chat.memory_recheck.run())['approved'] == 2


@pytest.mark.anyio
async def test_a_run_can_be_taken_back(runtime):
    store, chat, _model = runtime
    true, joke, unclear, edited = (waiting(store, text) for text in ('小林真的在学钢琴', '小林开玩笑说自己是龙', '看不出小林住在哪里', '小林真的爱喝茶'))
    run_id = (await chat.memory_recheck.run())['run_id']
    store.update_memory(edited['id'], {'content': '小林爱喝乌龙茶'})
    assert chat.memory_recheck.summary()['last']['reverted'] is False
    assert chat.memory_recheck.revert(run_id) == {'run_id': run_id, 'restored': 2, 'changed': 1}
    assert chat.memory_recheck.summary()['last']['reverted'] is True
    assert states(store, true, joke, unclear, edited) == ['pending', 'pending', 'pending', 'active']
    # They wait for the owner now, not for the next night.
    assert chat.memory_recheck.waiting() == [] and chat.memory_recheck.summary()['left'] == 3
    with pytest.raises(ValueError, match='没有找到'):
        chat.memory_recheck.revert('recheck-unknown')


def test_replies_are_read_strictly():
    lines = [{'i': 1, 'who': 'other', 'text': '你养猫吗'}, {'i': 2, 'who': 'member', 'text': '养了一只', 'source': True}]
    blocks = [{'n': 1, 'lines': lines}, {'n': 2, 'lines': lines}]

    def read(text):
        return memory_recheck.MemoryRecheck.verdicts(text, blocks)
    yes = '"parts":[["养了一只",2]],"verdict":"yes"'
    assert read('```json\n[{"n":1,%s,"reason":""},{"n":2,"parts":[["养猫",0]],"verdict":"no","reason":"joke"}]\n```' % yes) == {
        1: ('yes', ''), 2: ('no', 'joke')}
    # Unknown numbers, words and reasons are dropped; a number answered both ways is not decided.
    assert read('[{"n":1,%s},{"n":3,%s},{"n":true,"verdict":"no"},{"n":2,"verdict":"maybe"},"x"]' % (yes, yes)) == {1: ('yes', '')}
    assert read('[{"n":1,%s},{"n":1,"verdict":"no"},{"n":2,"verdict":"no","reason":"他在开玩笑"}]' % yes) == {2: ('no', '')}
    # "Yes" needs a line for every detail, one of them the member's own; otherwise the owner decides.
    assert read('[{"n":1,"parts":[["养了一只",2],["养猫",1]],"verdict":"yes"}]') == {1: ('yes', '')}
    for parts, why in (('[["养了一只",2],["是橘猫",0]]', 'added'), ('[["养了一只",2],["是橘猫",9]]', 'added'), ('[["养了一只",2],["是橘猫",[2]]]', 'added'),
                       ('[["养了一只",true]]', 'added'), ('["养了一只"]', 'added'), ('[[]]', 'added'), ('[["养猫",1]]', 'unclear'), ('[]', 'unclear'),
                       ('7', 'unclear'), ('null', 'unclear')):
        assert read('[{"n":1,"parts":%s,"verdict":"yes"}]' % parts) == {1: ('unsure', why)}, parts
    for text in ('', '[]', '{}', '好的', '[{"n":1,"verdict":"no"},{"n":1,"verdict":"unsure"}]', None):
        with pytest.raises(memory_recheck.UnreadableReply):
            read(text)


def test_it_runs_once_a_night_when_switched_on(runtime):
    store, chat, _model = runtime
    settings, recheck = chat.settings, chat.memory_recheck
    settings.data['time']['timezone'] = 'Asia/Shanghai'
    night = datetime(2026, 12, 24, 20, 30, tzinfo=timezone.utc)             # 04:30 in Shanghai on the 25th
    assert DEFAULTS['memory']['recheck_enabled'] is False and not recheck.due(night)
    settings.data['memory']['recheck_enabled'] = True
    assert recheck.due(night) and not recheck.due(night - timedelta(hours=1))
    for change in ({'paused': True}, {'memory': {**settings.data['memory'], 'review_mode': 'manual'}}):
        before = {key: settings.data[key] for key in change}
        settings.data.update(change)
        assert not recheck.due(night)
        settings.data.update(before)
    store.add_event('memory_recheck_run', '复核了待确认的记忆', total=1)
    ran = datetime.fromisoformat(store.list_events(limit=1)[0]['created_at'].replace('Z', '+00:00'))
    local = ran + timedelta(hours=8)
    later_today = local.replace(hour=23, minute=59) - timedelta(hours=8)
    assert not recheck.due(later_today) and recheck.due(later_today + timedelta(hours=5))


@pytest.mark.anyio
async def test_only_one_run_at_a_time_and_none_while_paused(runtime):
    store, chat, model = runtime
    waiting(store, '小林真的在学钢琴')
    recheck, seen = chat.memory_recheck, []

    def during():
        for start in (recheck.begin, lambda: recheck.revert(recheck.state['run_id'])):
            with pytest.raises(ValueError) as caught:
                start()
            seen.append(str(caught.value))
    model.during = during
    recheck.begin()
    await recheck._run_task
    assert seen == ['正在复核，请等这一轮结束', '这一轮还在进行，结束后才能撤销'] and recheck.state['approved'] == 1
    for change, text in (({'paused': True}, '已暂停'), ({'paused': False, 'memory': {**chat.settings.data['memory'], 'review_mode': 'manual'}}, '人工模式')):
        chat.settings.data.update(change)
        with pytest.raises(ValueError, match=text):
            recheck.begin()
    await recheck.close()


@pytest.mark.anyio
async def test_the_nightly_loop_keeps_going_after_an_error(runtime, monkeypatch):
    store, chat, _model = runtime
    monkeypatch.setattr(memory_recheck.MemoryRecheck, 'FIRST_DELAY_SECONDS', 0)
    monkeypatch.setattr(memory_recheck.MemoryRecheck, 'INTERVAL_SECONDS', .01)
    runs, enough = [], asyncio.Event()

    async def run(*, automatic):
        runs.append(automatic)
        if len(runs) == 1:
            raise RuntimeError('fixture')
        enough.set()
    monkeypatch.setattr(chat.memory_recheck, 'due', lambda now=None: True)
    monkeypatch.setattr(chat.memory_recheck, 'run', run)
    await chat.memory_recheck.start()
    await asyncio.wait_for(enough.wait(), 5)
    await chat.memory_recheck.close()
    assert runs[:2] == [True, True]
    assert any(event['kind'] == 'memory_recheck_error' for event in store.list_events(limit=20))


def test_the_switch_is_checked(tmp_path):
    settings = RealSettings(tmp_path)
    settings.update({'memory': {'recheck_enabled': True}})
    assert RealSettings(tmp_path).get()['memory']['recheck_enabled'] is True
    with pytest.raises(ValueError, match='夜间复核开关'):
        settings.update({'memory': {'recheck_enabled': 'yes'}})


def test_the_memory_page_can_start_follow_and_take_back_a_run(tmp_path):
    from fastapi.testclient import TestClient
    from shiori.api import create_app
    app = create_app(tmp_path, start_workers=False)
    chat, store = app.state.chat, app.state.store
    model = Model()
    chat.provider = model
    item = waiting(store, '小林真的在学钢琴')
    with TestClient(app) as client:
        client.headers.update({'Authorization': 'Bearer ' + app.state.settings.token})
        first = client.get('/api/memory/recheck').json()
        assert (first['enabled'], first['waiting'], first['last']) == (False, 1, None)
        assert client.post('/api/memory/recheck', json={}).json() == {'ok': True}
        for _ in range(200):
            after = client.get('/api/memory/recheck').json()
            if after['last']:
                break
        assert after['last']['approved'] == 1 and after['waiting'] == 0 and states(store, item) == ['active']
        assert client.post('/api/memory/recheck/revert', json={'run_id': 'consolidation-1'}).status_code == 400
        done = client.post('/api/memory/recheck/revert', json={'run_id': after['last']['run_id']}).json()
        assert done['restored'] == 1 and states(store, item) == ['pending']
