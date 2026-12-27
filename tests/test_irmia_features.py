import asyncio
import pytest
from shiori.mood import Mood
from shiori.prefix_audit import PrefixAudit
from shiori.memory_consolidation import MemoryConsolidation
from test_memory_consolidation import runtime, fragments, PRIVATE, TEXTS
from test_message_debounce import setup, send
from test_relation_summary import runtime as relation_runtime


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_cause_dedup_and_isolation(tmp_path):
    path = tmp_path / "mood.json"
    mood = Mood(path, clock=lambda: 1)
    mood.feel("p", {"joy": .5, "cause": "分享"}, 1, source="s", scope_id=PRIVATE)
    again = Mood(path, clock=lambda: 1)
    assert again.feel("p", {"joy": .5}, 1, source="s", scope_id=PRIVATE)["joy"] == .5
    assert not again.causes("p", "qq:group:1")
    assert again.causes("p", PRIVATE)[0]["reason"] == "分享"


def test_prefix_does_not_keep_raw_content():
    audit = PrefixAudit()
    payload = {"messages": [{"role": "system", "content": "secret"}]}
    assert audit.observe("a", payload) == "首次采样"
    assert "secret" not in repr(audit.previous)
    payload["messages"].append({"role": "user", "content": "hello"})
    assert audit.observe("a", payload) == "仅追加"
    payload["messages"][0]["content"] = "other"
    assert audit.observe("a", payload) == "系统与人格"
    payload["tools"] = [{"name": "tool"}]
    assert audit.observe("a", payload) == "工具"
    assert audit.observe("b", payload) == "首次采样"


@pytest.mark.anyio
async def test_restart_checkpoint(runtime):
    store, chat, model = runtime
    fragments(store, TEXTS)
    old = chat.memory_consolidation
    state = old.start(PRIVATE)
    await old.close()
    restored = MemoryConsolidation(chat)
    assert restored.state["resumable"]
    assert TEXTS[0] not in restored._path.read_text("utf8")
    with pytest.raises(ValueError):
        restored.resume("other", state["run_id"])
    restored.resume(PRIVATE, state["run_id"])
    await restored._task
    assert len(model.calls) == 1 and not restored._path.exists()


@pytest.mark.anyio
async def test_fixed_group_deadline(setup):
    store, config, chat, flow, sent, permission = setup
    config.config["debounce"].update(fixed_group=True, seconds=3, direct_seconds=3)
    try:
        await send(flow, "你好")
        key, batch = next(iter(flow._debounce_batches.items()))
        batch["created_at"] -= 5
        await asyncio.wait_for(flow._wait_debounce(key, batch), .5)
        assert batch["debounce_ms"] == 3000
    finally:
        await flow.close()


def test_repeat_evidence(relation_runtime):
    store, chat, model = relation_runtime
    for text in ("很棒", "很棒", "别再这样叫我"):
        store.add_message(PRIVATE, "42", "user", text)
    messages, _, _ = chat.relation_summaries._material(store.get_scope(PRIVATE))
    assert [m["text"] for m in messages] == ["很棒", "别再这样叫我"]

def test_interrupted_computer_only_reports_tool_name(tmp_path):
    from shiori.runs import RunManager
    runs = RunManager(tmp_path)
    result = runs.public(dict(kind="computer",status="interrupted",
        _state={"pending_tool":{"name":"write_file","arguments":{"secret":"not public"}}},
        events=[{"type":"tool_result"}]))
    assert result["recovery"] == {"pending":"write_file","recorded":1}
    assert "not public" not in str(result) and not result["resumable"]


@pytest.mark.anyio
async def test_skip_changed_checkpoint(runtime):
    store, chat, model = runtime
    items = fragments(store, TEXTS)
    old = chat.memory_consolidation
    state = old.start(PRIVATE)
    await old.close()
    store.update_memory(items[0]["id"], {"content":"内容已变更"})
    restored = MemoryConsolidation(chat)
    restored.resume(PRIVATE, state["run_id"])
    await restored._task
    assert not model.calls and restored.state["skipped"] == 1
