import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from shiori.db import Store
from shiori.settings import Settings
from shiori.provider import Provider, simple_turn, mood_work
from shiori.continuity import follow_up, opening_reason, schedule_hint
from shiori.efficiency import compact_context, only_reactions, batch_ready, reserve_learning
from shiori.observations import comparisons, spending
from shiori.consistency import review, _revision
from shiori.mood import Mood

NOW = datetime(2026, 12, 27, 8, tzinfo=timezone.utc)
SCOPE = "qq:private:92"


@pytest.fixture
def local(tmp_path):
    store = Store(tmp_path)
    store.upsert_scope(dict(id=SCOPE))
    try:
        yield store, Settings(tmp_path)
    finally:
        store.close()


def stamp(hours):
    return (NOW - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def test_tuning_round_trip_and_bounds(local):
    _, cfg = local
    cfg.update({"tuning": {"quick_chat": True, "jargon_daily": 5}})
    assert cfg.public()["tuning"]["quick_chat"]
    for key, value in (("quick_chat",1), ("jargon_daily",-1), ("jargon_batch",13), ("spike_factor",False)):
        with pytest.raises(ValueError):
            cfg.update({"tuning": {key:value}})


def test_group_batch_and_persistent_cap(local):
    store, settings = local
    small = [{"explicit":False}]
    waiting = {}
    assert not batch_ready(waiting,"a",small,3,0)
    assert not batch_ready(waiting,"b",small,3,900)
    assert batch_ready(waiting,"a",small,3,900)
    assert batch_ready(waiting,"b",[{"explicit":True}],3,901)
    assert batch_ready(waiting,"a",small*3,3,902)
    settings.update({"tuning":{"jargon_daily":1}})
    assert reserve_learning(store,settings,"a",3)
    assert not reserve_learning(store,settings,"b",3)


def test_compact_conversation_keeps_source_pointers_and_originals():
    rows=[dict(id=str(i),content="我"*180,**{"from":"other"}) for i in range(48)]
    rows[20]["from"]="member"
    selected=compact_context(rows)
    assert len(selected)==9 and selected[4]["id"]=="20"
    assert len(rows[20]["content"])==180 and len(selected[4]["content"])==64
    assert only_reactions([{"content":"哈哈哈"}])
    assert not only_reactions([{"content":"哈哈哈","metadata":{"images":["image"]}}])
    assert not only_reactions([{"content":"哈哈，我找到工作了"}])


def test_mood_scoped_persistent(tmp_path):
    path = tmp_path/"feelings.json"
    mood = Mood(path,clock=lambda:10)
    mood.feel("p",{"joy":1},1,user_id="a",scope_id="group")
    mood.feel("p",{"sadness":1},1,user_id="b",scope_id="group")
    restored = Mood(path,clock=lambda:10)
    assert "开心" in restored.note("p","group","a")
    assert "难过" not in restored.note("p","group","a")
    assert "难过" in restored.note("p","group","b")
    assert not restored.note("p","private","a")
    assert not restored.note("other","group","a")


def test_follow_up_is_bounded_and_cancellable():
    source=dict(role="user",user_id="92",id="one",created_at=stamp(25),content="我明天去面试")
    check=lambda history:follow_up(history,"92","你好",timezone.utc,NOW)
    assert check([source])=={"id":"one","topic":"面试"}
    for extra in ("面试过了","取消了","别再问了"):
        assert check([source,dict(source,content=extra)]) is None
    assert not check([source,dict(role="assistant",content="如何",metadata={"follow_up_source":"one"})])
    assert not check([dict(source,created_at=stamp(2))])
    assert not check([dict(source,created_at=stamp(110))])
    assert not check([dict(source,user_id="9")])
    assert not check([dict(source,content="朋友明天面试")])
    assert not check([dict(source,metadata={"forwarded":True})])


def test_group_uses_only_local_reasons():
    assert not opening_reason([{"text":"不要再打扰我"}],"音乐",None)
    assert "公开" in opening_reason([{"text":"大家觉得呢"}],"音乐",None)
    assert "共同" in opening_reason([{"text":"喜欢音乐"}],"音乐",None)
    assert "兴奋" in schedule_hint({"slot":{"title":"乐队排练"}})
    assert "紧张" in schedule_hint({"slot":{"title":"期末考试"}})


def test_model_report_and_usage_spike(local):
    store, settings = local
    for hour in range(1,8):
        store.record_usage(dict(purpose="chat",provider_id="p",model="m",input_tokens=5000,
                                created_at=stamp(hour+.2),ttft_ms=180))
    for i in range(5):
        store.record_usage(dict(purpose="chat",provider_id="p",model="m",input_tokens=12000,
                                created_at=stamp(.1),ttft_ms=400))
    assert spending(store,settings,NOW)==dict(tokens=60000,calls=5,baseline=5000,factor=3,spike=True)
    row=comparisons(store,(stamp(24),stamp(0)))["models"][0]
    assert row["first_ms"]==180 and row["slow_ms"]==400 and row["calls"]==12
    assert not spending(store,settings,NOW+timedelta(hours=2))["spike"]


def test_consistency_has_no_quote_of_private_lines(local):
    store,settings=local
    before=_revision(store,settings.get())
    remote=store.add_message("qq:group:8","7","user","敏感原文")
    store.add_message(SCOPE,"assistant","assistant","作为一个AI，内部内容",source_ids=[remote["id"]])
    result=review(store,SCOPE)
    assert {"会话隔离","角色语气"} <= {item["label"] for item in result["issues"]}
    assert "敏感原文" not in str(result) and "内部内容" not in str(result)
    assert before != _revision(store,dict(settings.get(),routing={"chat":"second"}))


def test_approved_routes_and_task_local_priority(local,monkeypatch):
    store, settings=local
    cfg=settings.get()
    cfg["model"].update(base_url="https://fixture.invalid/v1",model="primary")
    cfg["providers"]=[dict(cfg["model"],id="b",model="quick",tools=True,enabled=True)]
    cfg["routing"]["fallback"]=["b"]
    cfg["tuning"]["quick_chat"]=True
    engine=Provider(SimpleNamespace(get=lambda:cfg),store)
    calls=[]
    async def complete(messages,**kw):
        assert kw["before_send"]()
        calls.append(kw["config"]["model"])
        return dict(content="ok",usage={})
    monkeypatch.setattr(engine,"_complete",complete)
    async def run():
        data=[{"role":"user","content":"早安"}]
        with simple_turn(True):
            await engine.complete(data,scope_id=SCOPE)
        await engine.complete(data,scope_id=SCOPE)
        cfg["tuning"]["quick_chat"]=False
        with simple_turn(True):
            await engine.complete(data,scope_id=SCOPE)
        with mood_work():
            async with engine._provider_slot(cfg["model"],"gate"):
                assert engine._background_gate.active==1
        async with engine._provider_slot(cfg["model"],"gate"):
            assert engine._background_gate.active==0
    asyncio.run(run())
    assert calls==["quick","primary","primary"]


def test_follow_up_in_actual_prompt_requires_retained_source(local, monkeypatch):
    from shiori.chat import ChatService
    store, settings = local
    service = ChatService(store, settings, SimpleNamespace())
    plan = store.add_message(SCOPE, "92", "user", "明天考试")
    plan["sent_at"] = plan["created_at"] = (datetime.now(timezone.utc)-timedelta(days=1)).isoformat()
    current = store.add_message(SCOPE, "92", "user", "早安")

    def prompt():
        manifest = dict(message_ids=set(), memory_versions={}, jargon_versions={}, knowledge_refs={})
        messages = service._context(dict(id=SCOPE), "92", "早安", [], [], [], current["id"],
                                    manifest=manifest, history=[plan,current], group_request=None)
        return messages, manifest

    messages, manifest = prompt()
    assert manifest["follow_up_source"] == plan["id"]
    assert any("此前对方提到考试" in m["content"] for m in messages)
    if any(m.get("_shiori_clock") for m in messages):
        assert next(i for i,m in enumerate(messages) if "此前对方提到考试" in m["content"]) < next(
            i for i,m in enumerate(messages) if m.get("_shiori_clock"))
    monkeypatch.setattr(service, "_input_budget", lambda messages, **kw:
                        [m for m in messages if "明天考试" not in m["content"]])
    messages, manifest = prompt()
    assert "follow_up_source" not in manifest
    assert all("此前对方提到考试" not in m["content"] for m in messages)
