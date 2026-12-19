"""What a reply's memory slots hold (2026-12-06): fixed preferences only for how to address the person,
and vectors filled in for memories no search has touched yet. Local fakes only."""
from copy import deepcopy

import pytest

from shiori import memory as memory_module
from shiori.db import Store
from shiori.memory import MemoryEngine
from shiori.settings import DEFAULTS


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def preference(store, content, **fields):
    return store.create_memory({'scope_id': 'web:default', 'user_id': 'owner', 'kind': 'preference', 'content': content, **fields})


def test_only_naming_style_and_pinned_preferences_take_the_fixed_slots(tmp_path):
    # On the server three near-identical "他非常喜欢栗子" took three of five slots in every reply.
    store = Store(tmp_path)
    try:
        for index in range(3):
            preference(store, f'非常喜欢栗子的第{index}种说法', importance=0.9)
        name = preference(store, '希望被称呼为：汉娜', property='preferred_name', importance=0.6)
        pinned = preference(store, '喜欢黑咖啡', pinned=True, importance=0.3)
        fixed = store.profile_preferences('web:default', 'owner', 3, fixed_only=True)
        assert [item['id'] for item in fixed] == [pinned['id'], name['id']]
        assert len(store.profile_preferences('web:default', 'owner', 3)) == 3          # the plain view is unchanged
    finally:
        store.close()


@pytest.mark.anyio
async def test_backfill_gives_untouched_memories_a_vector(tmp_path, monkeypatch):
    store = Store(tmp_path)
    calls = []

    async def embed(texts, **kwargs):
        calls.append((len(texts), kwargs.get('background')))
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    settings = deepcopy(DEFAULTS)
    settings['memory'].update(semantic_enabled=True, semantic_timeout_seconds=120)
    engine = MemoryEngine(store, settings, embedding_fn=embed)
    try:
        first = store.create_memory({'scope_id': 'web:default', 'user_id': 'owner', 'kind': 'fact', 'content': '小林喜欢抹茶'})
        others = [store.create_memory({'scope_id': 'web:default', 'user_id': 'owner', 'kind': 'fact',
                                       'content': f'小林的第{index}件往事', 'importance': index / 60})
                  for index in range(60)]
        assert await engine.backfill_vectors() == 0               # the vector size is not known before any recall
        await engine.recall('web:default', 'owner', '抹茶')         # learns it, and indexes what it touched (≤ 12)
        await engine.wait_for_index()

        def covered():
            with engine._index_lock:
                refs = set(engine._connection().execute('SELECT memory_id, version FROM vector_refs').fetchall())
            return {item['id'] for item in [first, *others] if (item['id'], item['version']) in refs}
        before = covered()
        assert first['id'] in before and len(before) <= 12
        missing = sorted((item for item in others if item['id'] not in before), key=lambda item: -item['importance'])
        for index in range(48):
            preference(store, f'过期 {index}', valid_to='2020-01-01T00:00:00Z', importance=1)
        assert await engine.backfill_vectors(batches=2) == 24        # two batches of twelve
        await engine.wait_for_index()
        assert covered() - before == {item['id'] for item in missing[:24]}   # most important first
        while await engine.backfill_vectors():
            await engine.wait_for_index()
        assert covered() == {first['id'], *(item['id'] for item in others)}
        assert all(background for _, background in calls[1:])       # after the query vector, all in the background
        assert engine.indexing_status()['backfill_queued'] == len(missing)
        # Off when semantic search or background indexing is off.
        store.create_memory({'scope_id': 'web:default', 'user_id': 'owner', 'kind': 'fact', 'content': '新来的一条'})
        settings['memory']['background_indexing'] = False
        assert await engine.backfill_vectors() == 0
    finally:
        await engine.aclose()
        store.close()


@pytest.mark.anyio
async def test_the_backfill_loop_starts_and_stops_with_the_engine(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_module, 'BACKFILL_FIRST_DELAY', 0)
    store = Store(tmp_path)
    engine = MemoryEngine(store, {'memory': {'semantic_enabled': True}}, embedding_fn=None)
    try:
        engine.start_backfill()
        task = engine._backfill_task
        assert task is not None and not task.done()
        engine.start_backfill()
        assert engine._backfill_task is task                         # one loop at a time
    finally:
        await engine.aclose()
        store.close()
    assert task.done()
