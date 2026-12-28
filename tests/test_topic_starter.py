"""Opening a topic in a quiet group (topic_starter.py): off by default and hard
to trigger; when it does speak it is one line, stored as the bot's own."""
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from shiori import topic_starter as ts
from shiori.db import Store
from shiori.settings import DEFAULTS, Settings as SettingsStore

GROUP = 'qq:group:202'
# Stored messages always carry the real insertion time, so the tests run around the real present
# and move the older messages back in the database.
NOON = datetime.now(timezone.utc).replace(microsecond=0)
LOCAL_HOUR = (NOON + timedelta(hours=8)).hour                 # the default zone is UTC+8


def backdate(store, message, at):
    stamp = at.isoformat().replace('+00:00', 'Z')
    with store._lock, store._conn:
        store._conn.execute("UPDATE messages SET created_at=?, data=json_set(data,'$.created_at',?) WHERE id=?",
                            (stamp, stamp, message['id']))


@pytest.fixture
def anyio_backend():
    return 'asyncio'


class Settings:
    def __init__(self, **options):
        self.config = deepcopy(DEFAULTS)
        self.config['onebot'].update(enabled=True, chat_policy='blacklist')
        self.config['topic_starter'] = dict(ts.DEFAULTS, enabled=True, start_hour=0, end_hour=24, **options)

    def get(self):
        return deepcopy(self.config)


class Writer:
    def __init__(self, reply='昨晚那场流星雨有人拍到了吗'):
        self.calls, self.reply = [], reply

    async def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if isinstance(self.reply, Exception):
            raise self.reply
        return {'content': self.reply}


class Group:
    """A store with one group whose last messages are `quiet_for` old at NOON."""
    def __init__(self, tmp_path, *, quiet_for=timedelta(hours=4), messages=14, proactive=True):
        self.store = Store(tmp_path)
        self.store.upsert_scope({'id': GROUP, 'name': '观星群', 'proactive_reply': proactive})
        self.sent = []
        for index in range(messages):
            at = NOON - quiet_for - timedelta(minutes=(messages - index) * 3)
            backdate(self.store, self.store.add_message(GROUP, str(300 + index % 3), 'user', f'聊到第 {index} 句',
                                                        sender_name=f'成员{index % 3}'), at)

    async def send(self, scope_id, text):
        self.sent.append((scope_id, text))
        return True

    def starter(self, settings, writer, **options):
        self.noted = []
        return ts.TopicStarter(self.store, settings, writer, self.send,
                               note_reply=lambda scope_id, user_id, proactive=False: self.noted.append((scope_id, proactive)), **options)


def test_the_settings_section_is_off_by_default_and_validated(tmp_path):
    assert ts.DEFAULTS['enabled'] is False and ts.validate({}) == ts.DEFAULTS
    for bad in ({'enabled': 'yes'}, {'quiet_minutes': 5}, {'gap_hours': 1}, {'start_hour': 22, 'end_hour': 10}, {'end_hour': 30}, {'x': 1}):
        with pytest.raises(ValueError):
            ts.validate(bad)
    settings = SettingsStore(tmp_path)
    assert settings.get()['topic_starter'] == ts.DEFAULTS
    assert settings.update({'topic_starter': {'enabled': True, 'quiet_minutes': 240}})['topic_starter']['quiet_minutes'] == 240
    for text, expected in (('“昨晚的流星雨有人拍到了吗”\n（解释）', '昨晚的流星雨有人拍到了吗'), ('SKIP', ''), ('skip。', ''), ('', ''),
                           ('@成员A 你在吗', ''), ('字' * 300, '字' * ts.MAX_CHARS)):
        assert ts._line(text) == expected


@pytest.mark.anyio
async def test_a_quiet_but_lively_group_gets_one_line_stored_as_the_bots_own(tmp_path):
    group, writer = Group(tmp_path), Writer()
    starter = group.starter(Settings(), writer)
    assert await starter.tick(NOON) == GROUP
    assert group.sent == [(GROUP, '昨晚那场流星雨有人拍到了吗')] and group.noted == [(GROUP, True)]
    last = group.store.list_messages(GROUP, limit=1)[-1]
    assert last['role'] == 'assistant' and last['content'] == '昨晚那场流星雨有人拍到了吗' and last['metadata']['topic_starter'] is True
    system, options = writer.calls[0][0][0]['content'], writer.calls[0][1]
    payload = json.loads(writer.calls[0][0][1]['content'])
    assert options['purpose'] == 'topic_starter' and 'SKIP' in system
    assert payload['local_time'] == (NOON + timedelta(hours=8)).strftime('%H:%M')
    assert len(payload['recent']) == 14 <= ts.RECENT_FOR_PROMPT and payload['recent'][-1] == {'from': '成员1', 'text': '聊到第 13 句'}
    event = next(item['details'] for item in group.store.list_events(10) if item['kind'] == 'topic_starter')
    assert event['delivered'] is True and event['quiet_minutes'] == 243
    # It has the last word now, and the gap holds even after members answer and go quiet again.
    assert await starter.tick(NOON + timedelta(minutes=5)) is None
    group.store.add_message(GROUP, '303', 'user', '拍到了一颗')
    assert await starter.tick(NOON + timedelta(hours=5)) is None and len(writer.calls) == 1
    # A restart forgets nothing: the stored line says when it last spoke first.
    fresh = group.starter(Settings(), writer)
    assert await fresh.tick(NOON + timedelta(hours=5)) is None and len(writer.calls) == 1
    group.store.close()


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['off', 'paused', 'night', 'chatting', 'dead', 'no_unprompted', 'quiet_mode', 'offline', 'not_allowed'])
async def test_it_stays_silent_whenever_a_condition_is_missing(tmp_path, case):
    settings, writer, at, options = Settings(), Writer(), NOON, {}
    group = Group(tmp_path, quiet_for=timedelta(minutes=20) if case == 'chatting' else timedelta(hours=4),
                  messages=3 if case == 'dead' else 14, proactive=case != 'no_unprompted')
    if case == 'off':
        settings.config['topic_starter']['enabled'] = False
    elif case == 'paused':
        settings.config['paused'] = True
    elif case == 'night':                                     # the present hour is outside the allowed hours
        settings.config['topic_starter'].update({'start_hour': LOCAL_HOUR + 1, 'end_hour': 24} if LOCAL_HOUR < 23
                                                else {'start_hour': 0, 'end_hour': 23})
    elif case == 'quiet_mode':
        group.store.upsert_scope({'id': GROUP, 'activity': 'quiet'})
    elif case == 'offline':
        options['connected'] = lambda: False
    elif case == 'not_allowed':
        options['allowed'] = lambda scope_id: False
    starter = group.starter(settings, writer, **options)
    assert await starter.tick(at) is None and not group.sent and not writer.calls
    group.store.close()


@pytest.mark.anyio
async def test_a_skip_or_a_failure_sends_nothing_and_is_not_retried_at_once(tmp_path):
    group, writer = Group(tmp_path), Writer('SKIP')
    starter = group.starter(Settings(), writer)
    assert await starter.tick(NOON) is None and not group.sent and len(writer.calls) == 1
    assert await starter.tick(NOON + timedelta(minutes=30)) is None and len(writer.calls) == 1
    writer.reply = RuntimeError('model down')
    assert await starter.tick(NOON + timedelta(hours=3)) is None and not group.sent and len(writer.calls) == 2
    assert any(item['kind'] == 'topic_starter_error' for item in group.store.list_events(10))
    group.store.close()


@pytest.mark.anyio
async def test_a_message_arriving_while_it_writes_cancels_the_line(tmp_path):
    group = Group(tmp_path)

    class Slow(Writer):
        async def complete(self, messages, **kwargs):
            group.store.add_message(GROUP, '303', 'user', '有人在吗')
            return await super().complete(messages, **kwargs)
    starter = group.starter(Settings(), Slow())
    assert await starter.tick(NOON) is None and not group.sent
    group.store.close()


@pytest.mark.anyio
async def test_an_undelivered_line_is_not_stored(tmp_path):
    group = Group(tmp_path)

    async def failing(scope_id, text):
        return False
    starter = ts.TopicStarter(group.store, Settings(), Writer(), failing)
    assert await starter.tick(NOON) is None
    assert group.store.list_messages(GROUP, limit=1)[-1]['role'] == 'user'
    assert await starter.tick(NOON + timedelta(minutes=5)) is None     # and the gap still applies
    group.store.close()

@pytest.mark.anyio
async def test_private_starter_exact_access_and_no_chasing(tmp_path):
    store, settings, writer = Store(tmp_path), Settings(), Writer()
    sent = []
    async def send(scope, text):
        sent.append(scope)
        return True
    for number in ('1234567', '123456'):
        scope = 'qq:private:' + number
        store.upsert_scope({'id':scope, 'proactive_reply':True})
        for i in range(3):
            backdate(store, store.add_message(scope, number, 'user', '星空' + number),
                     NOON-timedelta(hours=5, minutes=5-i))
        backdate(store, store.add_message(scope, 'assistant', 'assistant', '晚安'), NOON-timedelta(hours=4))
    starter = ts.TopicStarter(store, settings, writer, send)
    assert await starter.tick(NOON) is None and not writer.calls
    settings.config['topic_starter']['private_ids'] = ['123456']
    blocked = ts.TopicStarter(store, settings, writer, send, allowed=lambda _:False)
    assert await blocked.tick(NOON) is None and not writer.calls
    assert await starter.tick(NOON) == scope
    assert sent == [scope] and '一对一' in writer.calls[0][0][0]['content']
    assert '1234567' not in str(writer.calls)
    restarted = ts.TopicStarter(store, settings, writer, send)
    assert await restarted.tick(NOON+timedelta(hours=26)) is None
    assert len(writer.calls) == 1
    backdate(store, store.add_message(scope, '123456', 'user', '别打扰我'), NOON+timedelta(hours=22))
    assert await restarted.tick(NOON+timedelta(hours=26)) is None
    assert len(writer.calls) == 1
    store.close()


def test_private_ids_roundtrip(tmp_path):
    for ids in ('123456', [123456], ['*'], [''], ['123456:7']):
        with pytest.raises(ValueError):
            ts.validate({'private_ids':ids})
    SettingsStore(tmp_path).update({'topic_starter':{'private_ids':['123456','123456']}})
    assert SettingsStore(tmp_path).get()['topic_starter']['private_ids'] == ['123456']

def test_private_policy_isolated():
    valid=ts.validate(dict(private={'daily':2,'quiet_minutes':40,'adaptive':False}))
    assert valid['quiet_minutes']==180 and valid['daily']==1 and valid['adaptive']
    for patch in [{'daily':0},{'private':{'start_hour':23}},{'private':{'enabled':True}},
                  {'private':{'quiet_minutes':False}},{'adaptive':1}]:
        with pytest.raises(ValueError):
            ts.validate(patch)


@pytest.mark.anyio
async def test_preview_single_use_and_report(tmp_path):
    group=Group(tmp_path)
    starter=group.starter(Settings(),Writer())
    draft=await starter.manual(GROUP)
    assert not group.sent
    assert await starter.manual(GROUP,draft['token'])=={'sent':True}
    with pytest.raises(ValueError):
        await starter.manual(GROUP,draft['token'])
    assert len(group.sent)==1
    report=starter.report()[0]
    assert report['starts']==1 and report['last'] and report['history'][0]['motive']
    assert draft['text'] not in str(report)
    group.store.close()


@pytest.mark.anyio
async def test_preview_must_revalidate_before_send(tmp_path):
    group=Group(tmp_path)
    starter=group.starter(Settings(),Writer())
    draft=await starter.manual(GROUP)
    group.store.add_message(GROUP,'300','user','新消息')
    with pytest.raises(ValueError):
        await starter.manual(GROUP,draft['token'])
    assert not group.sent
    group.store.close()


@pytest.mark.anyio
async def test_failed_send_has_short_backoff_not_daily_cooldown(tmp_path):
    group=Group(tmp_path)
    attempts=[]
    async def send(*args):
        attempts.append(1)
        return len(attempts)>1
    starter=ts.TopicStarter(group.store,Settings(),Writer(),send)
    assert not await starter.tick(NOON)
    assert not await starter.tick(NOON+timedelta(minutes=10))
    assert await starter.tick(NOON+timedelta(minutes=31))==GROUP
    assert len(attempts)==2
    group.store.close()


@pytest.mark.anyio
async def test_private_signals_and_dedup(tmp_path):
    from types import SimpleNamespace
    group=Group(tmp_path)
    group.store.upsert_scope(dict(id=GROUP,enabled=False))
    sid='qq:private:123456'
    group.store.upsert_scope(dict(id=sid,proactive_reply=True))
    settings=Settings()
    settings.config['topic_starter']['private_ids']=['123456']
    settings.config['mood']['enabled']=True
    for i in range(3):
        backdate(group.store,group.store.add_message(sid,'123456','user','明天考试',sent_at=(NOON-timedelta(days=1)).isoformat()),
                 NOON-timedelta(days=1,minutes=3-i))
    writer=Writer()
    starter=group.starter(settings,writer,mood=SimpleNamespace(note=lambda *a:'期待'),
                          schedule=SimpleNamespace(context=lambda *a,**kw:{'slot':{'title':'排练'}}))
    assert await starter.tick(NOON)==sid
    payload=json.loads(writer.calls[0][0][1]['content'])
    assert '考试' in payload['reason'] and payload['mood']=='期待' and payload['schedule']=='排练'
    assert '聊到第' not in str(payload)
    # Match the simulated clock even if test collection ran several minutes ago.
    backdate(group.store, group.store.list_messages(sid, limit=1)[0], NOON)
    backdate(group.store,group.store.add_message(sid,'123456','user','我考完了'),NOON+timedelta(minutes=3))
    assert not await starter.tick(NOON+timedelta(hours=26))
    assert len(writer.calls)==2 and len(group.sent)==1
    group.store.close()


def test_motives_boundaries_and_local_habits():
    from shiori.opening_signals import activity, boundary, motive, similar, stats
    def user(text,hours):
        return dict(id=str(hours),role='user',user_id='1',content=text,created_at=(NOON-timedelta(hours=hours)).isoformat())
    def label(text,hours=5,interest=''):
        return motive([user(text,hours)],True,NOON,timezone.utc,'',interest,'',{'replies':1})[0]
    assert label('最近压力好大')=='关心'
    assert label('改天接着聊')=='延续'
    assert label('早安',interest='摄影')=='好奇'
    assert label('早安',30)=='想念'
    assert label('早安')=='分享'
    assert label('明天比赛',24)=='跟进'
    assert not boundary([user('别问这个问题',3)],NOON,True)
    assert boundary([user('别再主动找我',30)],NOON,True)
    assert not boundary([user('别再主动找我',30),user('可以主动找我',2)],NOON,True)
    assert similar('想吃巧克力吗',['今天买了巧克力'])
    assert activity([user('hi',i*24) for i in range(4)],timezone.utc,NOON)==(NOON.hour//3,4)
    records=[dict(user('开场',5),role='assistant',metadata={'topic_starter':True}),user('a',4),user('b',1)]
    assert stats(records,NOON)==dict(starts=1,samples=1,replies=1,turns=1)


def test_opening_admin_api(tmp_path):
    from fastapi.testclient import TestClient
    from auth_helpers import password_login
    from shiori.api import create_app
    app=create_app(tmp_path,start_workers=False)
    with TestClient(app) as client:
        assert client.get('/api/topic-starter').status_code==401
        assert client.post('/api/topic-starter/send',json={}).status_code==401
        password_login(client,app)
        cfg=dict(enabled=True,private_ids=['123456'],private=dict(daily=2,quiet_minutes=75))
        assert client.put('/api/settings',json={'topic_starter':cfg}).status_code==200
        assert client.get('/api/settings').json()['topic_starter']['private']['daily']==2
        assert client.get('/api/topic-starter').status_code==200
        for action in ('preview','send'):
            assert 400<=client.post('/api/topic-starter/'+action,json={'scope_id':'qq:private:999999'}).status_code<500


@pytest.mark.anyio
async def test_deleted_preference_or_expired_draft_cannot_be_sent(tmp_path):
    group=Group(tmp_path)
    sid='qq:private:123456'
    group.store.upsert_scope(dict(id=sid,proactive_reply=True,auto_memory=True))
    settings=Settings()
    settings.config['topic_starter']['private_ids']=['123456']
    persona=group.store.get_persona('default')
    group.store.save_persona(dict(persona,interests='摄影'))
    for i in range(3):
        backdate(group.store,group.store.add_message(sid,'123456','user','一起出去玩'),NOON-timedelta(hours=5,minutes=i))
    pref=group.store.create_memory(dict(scope_id=sid,user_id='123456',kind='preference',content='我喜欢摄影，隐私词'))
    writer=Writer()
    starter=group.starter(settings,writer)
    draft=await starter.manual(sid)
    payload=writer.calls[0][0][1]['content']
    assert json.loads(payload)['common_interest']=='摄影' and '隐私词' not in payload
    group.store.delete_memory(pref['id'])
    with pytest.raises(ValueError):
        await starter.manual(sid,draft['token'])
    draft=await starter.manual(sid)
    token,expiry,*rest=starter._drafts[sid]
    starter._drafts[sid]=(token,expiry-timedelta(minutes=4),*rest)
    with pytest.raises(ValueError):
        await starter.manual(sid,draft['token'])
    assert not group.sent
    group.store.close()


@pytest.mark.anyio
async def test_familiar_contact_dynamic_hours_and_real_history(tmp_path):
    from shiori.chat import ChatService
    group=Group(tmp_path)
    group.store.upsert_scope(dict(id=GROUP,enabled=False))
    settings=Settings()
    settings.config['topic_starter']['private_ids']=['123456']
    sid='qq:private:123456'
    group.store.upsert_scope(dict(id=sid,proactive_reply=True))
    for days in (6,5,4):
        backdate(group.store,group.store.add_message(sid,'123456','user','我准备去看星星'),
                 NOON-timedelta(days=days,hours=7))
    writer=Writer()
    chat=ChatService(group.store,settings,writer)
    starter=group.starter(settings,writer,history=chat._history)
    report=starter.report()[0]
    assert report['delay']==60 and report['peak'] is not None
    settings.config['topic_starter']['private']={'adaptive':False}
    assert starter.report()[0]['delay']==0
    assert await starter.tick(NOON)==sid
    assert len(group.sent)==1
    await chat.close()
    group.store.close()


@pytest.mark.anyio
async def test_transient_retry_is_rechecked_and_stops_after_delivery(tmp_path):
    from shiori.provider import ProviderTimeoutError
    group = Group(tmp_path)
    writer = Writer(ProviderTimeoutError("timeout"))
    cfg = Settings()
    starter = group.starter(cfg, writer)
    assert not await starter.tick(NOON)
    assert not await starter.tick(NOON + timedelta(minutes=4))
    assert len(writer.calls) == 1
    assert not await starter.tick(NOON + timedelta(minutes=5))
    writer.reply = "一起看看星星吧"
    assert not await starter.tick(NOON + timedelta(minutes=19))
    cfg.config['paused'] = True
    assert not await starter.tick(NOON + timedelta(minutes=20))
    assert len(writer.calls) == 2
    cfg.config['paused'] = False
    assert await starter.tick(NOON + timedelta(minutes=21)) == GROUP
    assert not await starter.tick(NOON + timedelta(minutes=26))
    assert len(group.sent) == 1 and not starter._retry
    group.store.close()
