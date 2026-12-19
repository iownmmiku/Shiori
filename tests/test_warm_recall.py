"""While the bot waits for someone to finish typing (debounce), the query vector the reply's
memory recall will need is computed ahead, so the reply finds it cached (12-12: the query vector
took 0.6 s at the median of a 2.2 s recall on the server)."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from shiori.db import Store
from shiori.memory import MemoryEngine
from shiori.settings import DEFAULTS
from shiori.social import ConversationFlow


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def engine_for(tmp_path, embed, **options):
    cfg = deepcopy(DEFAULTS)
    cfg['model'].update(base_url='https://fixture.invalid/v1', model='chat')
    cfg['memory'].update(semantic_enabled=True, embedding_model='fixture', background_indexing=True, semantic_timeout_seconds=120,
                         query_cache_ttl_seconds=30, query_cache_entries=64, vector_cache_mb=1, **options)
    store = Store(tmp_path)
    store.create_memory({'scope_id': 'web:default', 'user_id': 'owner', 'content': '咖啡饮料偏好', 'status': 'active'})
    return store, MemoryEngine(store, cfg, embed, foreground_busy=lambda: True)


@pytest.mark.anyio
async def test_a_warmed_query_is_a_cache_hit_for_the_recall(tmp_path):
    calls = []

    async def embed(texts, **kwargs):
        calls.append(tuple(texts))
        return [[1., 0.] for _ in texts]
    store, engine = engine_for(tmp_path, embed)
    try:
        assert await engine.warm_query('web:default', 'owner', '咖啡饮料') is True
        result = await engine.inspect('web:default', 'owner', '咖啡饮料')
        assert result['items'] and result['semantic']['query_cache_hit'] is True
        assert calls == [('咖啡饮料',)]
    finally:
        await engine.aclose()
        store.close()


@pytest.mark.anyio
async def test_nothing_is_warmed_without_semantic_search_or_on_failure(tmp_path):
    calls = []

    async def embed(texts, **kwargs):
        calls.append(tuple(texts))
        raise RuntimeError('service down')
    store, engine = engine_for(tmp_path, embed)
    try:
        assert await engine.warm_query('web:default', 'owner', '咖啡饮料') is False   # failure is swallowed
        engine.settings['memory']['semantic_enabled'] = False
        assert await engine.warm_query('web:default', 'owner', '咖啡饮料') is False
        assert await engine.warm_query('web:default', 'owner', '  ') is False
        assert len(calls) == 1
    finally:
        await engine.aclose()
        store.close()


def entry(user, text, direct=False):
    return {'message': {'id': f'{user}-{text}', 'user_id': user}, 'text': text, 'direct': direct}


@pytest.mark.anyio
async def test_the_debounce_wait_warms_private_turns_and_group_turns_said_to_her():
    warmed = []

    async def warm_query(scope_id, user_id, query):
        warmed.append((scope_id, user_id, query))
        return True
    flow = ConversationFlow.__new__(ConversationFlow)
    flow.chat = SimpleNamespace(memory=SimpleNamespace(warm_query=warm_query))
    flow._warm_tasks = set()
    flow._warming_scopes = {}

    private = {'entries': [entry('101', '在吗')]}
    covered = flow._warm_recall(('qq:private:101', '101'), private, 0)
    assert flow._warm_recall(('qq:private:101', '101'), private, covered) == covered   # nothing new: not again
    private['entries'].append(entry('101', '今天喝什么 '))
    flow._warm_recall(('qq:private:101', '101'), private, covered)

    group = {'entries': [entry('102', '路过')]}
    assert flow._warm_recall(('qq:group:202', 'group'), group, 0) == 0      # not said to her
    group['entries'].append(entry('103', '栞栞在吗', direct=True))
    flow._warm_recall(('qq:group:202', 'group'), group, 0)
    await asyncio.gather(*list(flow._warm_tasks))
    # The same text and actor the reply will pass to recall: entries joined, the last speaker.
    assert warmed == [('qq:private:101', '101', '在吗'), ('qq:private:101', '101', '在吗\n今天喝什么'),
                      ('qq:group:202', '103', '路过\n栞栞在吗')]


@pytest.mark.anyio
async def test_a_flow_without_a_memory_engine_is_left_alone():
    flow = ConversationFlow.__new__(ConversationFlow)
    flow.chat = SimpleNamespace()
    flow._warm_tasks = set()
    flow._warming_scopes = {}
    assert flow._warm_recall(('qq:private:101', '101'), {'entries': [entry('101', '在吗')]}, 0) == 1
    assert not flow._warm_tasks


@pytest.mark.anyio
async def test_latest_input_only_after_quiet_period():
    import time
    warmed = []

    async def warm_query(scope, user, query):
        warmed.append(query)

    flow = ConversationFlow.__new__(ConversationFlow)
    flow.chat = SimpleNamespace(memory=SimpleNamespace(warm_query=warm_query))
    flow._warm_tasks = set()
    flow._warming_scopes = {}
    flow.settings = SimpleNamespace(get=lambda: {'debounce': {'enabled': True, 'seconds': .65}})
    flow.store = SimpleNamespace(get_scope=lambda scope: {})
    flow._debounce_current = lambda *args: True
    key = ('qq:private:101', '101')
    batch = dict(entries=[], last_at=time.monotonic(), created_at=time.monotonic(), sealed=False, ready=asyncio.Event())
    flow._debounce_batches = {key: batch}
    task = asyncio.create_task(flow._wait_debounce(key, batch))
    for i in range(7):
        batch['entries'].append(entry('101', str(i)))
        batch['last_at'] = time.monotonic()
        batch['ready'].set()
        await asyncio.sleep(.02)
    assert not warmed
    await task
    await flow._wait_debounce(key, batch)
    assert warmed == ['0\n1\n2\n3\n4\n5\n6']
    batch['sealed'] = True
    batch['entries'].append(entry('101', '7'))
    await flow._wait_debounce(key, batch)
    assert len(warmed) == 1


@pytest.mark.anyio
async def test_warming_cost_and_local_recall_without_scope_scan(tmp_path, monkeypatch):
    import httpx
    from shiori.provider import Provider
    from shiori.statistics import activity

    async def post(client, url, **kwargs):
        return httpx.Response(200, json={'data': [{'index': 0, 'embedding': [1., 0.]}],
                                         'usage': {'prompt_tokens': 10}})

    monkeypatch.setattr(httpx.AsyncClient, 'post', post)
    store, engine = engine_for(tmp_path, None)
    engine.settings['memory']['embedding_price'] = 2
    provider = Provider(SimpleNamespace(get=lambda: deepcopy(engine.settings)), store)
    engine.embedding_fn = provider.embed
    monkeypatch.setattr(store, 'list_scopes', lambda: pytest.fail('local recall scanned other chats'))
    try:
        assert await engine.warm_query('web:default', 'owner', '咖啡')
        assert await engine.warm_query('web:default', 'owner', '咖啡')
        assert await engine.warm_query('web:default', 'owner', '茶')
        for _ in range(2):
            result = await engine.inspect('web:default', 'owner', '咖啡')
            assert result['semantic']['query_cache_hit'], result['semantic']
        row, = activity(store, ('2000', '2999'))['purposes']
        assert row['purpose'] == 'embedding_warm' and row['hits'] == 1 and row['calls'] == 2
        assert row['unused_cost'] == row['cost'] / 2 > 0
    finally:
        await engine.aclose()
        store.close()
