import asyncio
from datetime import datetime, timezone, timedelta
import threading
from types import SimpleNamespace

import pytest

from shiori.db import Store
from shiori.settings import Settings
from shiori.provider import Provider, ProviderTimeoutError
from shiori.social import ConversationFlow
from shiori.observations import diagnostics
from shiori.efficiency import jargon_examples, planner_context


@pytest.fixture
def local(tmp_path):
    store = Store(tmp_path)
    try:
        yield store, Settings(tmp_path)
    finally:
        store.close()


def test_only_live_stream_with_backup_tightens_after_timeout(local, monkeypatch):
    store, settings = local
    cfg = settings.get()
    cfg['model'].update(base_url='https://fixture.invalid/v1', model='primary', stream_mode='on',
                        first_token_timeout_seconds=30, timeout_fallback=True)
    cfg['providers'] = [dict(cfg['model'], id='b', model='backup', enabled=True)]
    cfg['routing']['fallback'] = ['b']
    provider = Provider(SimpleNamespace(get=lambda:cfg), store)
    calls = []

    async def mock(messages, **kwargs):
        model = kwargs['config']
        assert kwargs['before_send']()
        calls.append((model['model'], model['first_token_timeout_seconds']))
        if len(calls)==1:
            raise ProviderTimeoutError('test', retryable=True)
        return dict(content='ok', usage={})

    monkeypatch.setattr(provider, '_complete', mock)
    async def run():
        for i in range(3):
            await provider.complete([dict(role='user',content='问候')])
    asyncio.run(run())
    assert calls == [('primary',30),('backup',30),('primary',20),('primary',30)]
    assert cfg['model']['first_token_timeout_seconds']==30


def test_diagnostics_separates_cancellations_and_never_exports_text(local):
    store, _ = local
    for reason in ['cancelled','provider_timeout','stream_stalled','unknown']:
        store.record_usage(dict(purpose='chat', model='test', unconfirmed=True, termination_reason=reason))
    store.add_event('loop_stall','private body',seconds=2.99,stack=['private path'])
    store.add_event('topic_starter_error','private body',retry_minutes=5)
    now = datetime.now(timezone.utc)
    data = diagnostics(store,((now-timedelta(hours=1)).isoformat(),(now+timedelta(hours=1)).isoformat()))
    assert data['cancelled']==1 and data['unknown']==1 and data['failures']==2 and data['retries']==1
    assert any(x['longest']==2.99 for x in data['events'])
    assert 'private' not in str(data)


def test_smaller_payloads_keep_references_and_speakers():
    history = [dict(id=str(i),text=str(i),**{'from': 'user'+str(i)}) for i in range(14)]
    history[2]['to']=['你']
    history[3]['images']=['图']
    payload=dict(history=history,current_from='user1',current_reply_to_source_id='0')
    result=planner_context(payload)
    assert result['history']==history[:4]+history[-8:] and len(history)==14
    rows=[dict(id=str(i),user_id='a' if i else 'b',content='用例'+str(i)) for i in range(6)]
    candidate=dict(messages=rows,explicit=False)
    short=jargon_examples(candidate,True)
    assert len(short)==3 and rows[0] in short and rows[-1] in short
    assert jargon_examples(candidate,False)==rows
    assert jargon_examples(dict(candidate,explicit=True),True)==rows


def test_debounce_get_scope_does_not_block_loop(local,monkeypatch):
    store, settings = local
    flow = ConversationFlow(store, settings, None, None, lambda *a:True)
    tid = threading.get_ident()
    workers=[]
    def read_scope(sid):
        workers.append(threading.get_ident())
        return {}
    monkeypatch.setattr(store,'get_scope',read_scope)
    asyncio.run(flow._wait_debounce(('qq:private:123456','123456'),dict(discarded=False,epoch=-1)))
    assert workers and tid not in workers
