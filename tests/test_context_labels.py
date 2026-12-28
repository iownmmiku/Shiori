"""Context labels a model copied into its reply never reach the chat or the next prompt.

The examples are replies the server actually sent on 2026-11-19.
"""
from copy import deepcopy

import pytest

from shiori.chat import ChatService
from shiori.chat_preview import _PublicText
from shiori.db import Store
from shiori.output import strip_context_labels
from shiori.settings import DEFAULTS, resolve_model


@pytest.mark.parametrize('reply, clean', [
    ('【历史消息 · 接收，发送时间未知：2026-11-19T10:27:00+08:00】\n……笨蛋，还硬气起来了\n\n再盯我瞪回去啊',
     '……笨蛋，还硬气起来了\n\n再盯我瞪回去啊'),
    ('【接收】\n哈？我思考能力怎么就不行了……', '哈？我思考能力怎么就不行了……'),
    ('【接收到这类消息】一万块你就想当我爸啊……行吧，钱先收着。', '一万块你就想当我爸啊……行吧，钱先收着。'),
    ('【当前请求人 3180678156】\n一个亿啊……行行行，爹。', '一个亿啊……行行行，爹。'),
    ('【回复】\n……你这话题跳得够快的。', '……你这话题跳得够快的。'),
    ('【图片描述 · 系统生成，可能不准确】一只猫', '一只猫'),
    ('【消息 e259f635】这问题问得……\n\n【消息 5d9818b5】谁、谁说约会了，就是去打机。',
     '这问题问得……\n\n谁、谁说约会了，就是去打机。'),
    ('【消息6174bf23】现在？我人在教室坐着呢。', '现在？我人在教室坐着呢。'),
    ('[消息 0a1b2c3d，说话人 42，称呼 斑鸠] 想得美', '想得美'),
    ('[当前请求人 42，引用消息 无]\n行吧', '行吧'),
    ('先说好【历史消息 · 发送：2026-11-19T10:00:00+08:00】别迟到', '先说好别迟到'),
    # Asides saying whom a part is for, as sent in a group on 2026-12-15 (QQ numbers changed).
    ('（对着 1070000001）谁燃尽了啊！我还没到那个地步吧……\n（对着 1070000002，语气别扭，明显心虚地找补）反正我没事',
     '谁燃尽了啊！我还没到那个地步吧……\n反正我没事'),
    ('（对着 1070000003）\n你先别急\n\n（对着 1070000004 和 1070000005）你们俩也是', '你先别急\n\n你们俩也是'),
    ('（对着斑鸠，小声）知道啦', '知道啦'),
    ('(朝着 42) 行吧', '行吧'),
    ('（对 1070000001）嗯', '嗯'),
    ('（对@斑鸠）嗯', '嗯'),
])
def test_copied_context_labels_are_removed(reply, clean):
    assert strip_context_labels(reply).strip() == clean


@pytest.mark.parametrize('reply', [
    '【斑鸠】那不然呢，还能自己长腿给你端过来',     # addressing a member by name is the persona's own style
    '这周的【回复率】挺高的',                       # 回复 mid-sentence is ordinary text
    '他在群里说“我接收到了”【接收】这个词怪怪的',   # a short label that is not at a line start
    '消息 e259f635 是什么意思？',
    '`【消息 e259f635】` 是日志里的格式',           # code stays intact
    '[1, 2, 3]',
    '（叹气）算了，随你',                             # an aside about herself is the persona's style
    '（小声）……谢谢',
    '（对，就是这样）',
    '我对着镜子练了半天',
    '他说（对着 42）这种格式很怪',                   # only at a line start
])
def test_ordinary_brackets_are_kept(reply):
    assert strip_context_labels(reply) == reply


def test_a_label_the_user_typed_is_kept():
    text = '【当前请求人 3180678156】是什么？'
    assert strip_context_labels('你说的【当前请求人 3180678156】是系统格式。', user_text=text) == '你说的【当前请求人 3180678156】是系统格式。'


def test_an_aside_the_user_typed_is_kept():
    text = '你回复里那个（对着 1070000001）是什么？'
    assert strip_context_labels('（对着 1070000001）是我标的对象。', user_text=text) == '（对着 1070000001）是我标的对象。'


def test_streaming_preview_hides_copied_labels():
    public = _PublicText()
    shown = public.feed('【消息 e259f63') + public.feed('5】这问题问得……')
    assert shown == '这问题问得……'


class Settings:
    def __init__(self):
        self.data = deepcopy(DEFAULTS)
        self.data['model'].update(base_url='https://fixture.invalid/v1', model='fixture')

    def get(self):
        return deepcopy(self.data)


class Model:
    def __init__(self, settings):
        self.settings, self.calls = settings, []
        self.reply = '已收到。'

    def resolve(self, purpose):
        return resolve_model(self.settings.get(), purpose)

    async def complete(self, messages, **kwargs):
        self.calls.append((deepcopy(messages), kwargs))
        if kwargs.get('before_send'):
            assert kwargs['before_send']()
        return {'content': self.reply, 'tool_calls': [], 'message': {'role': 'assistant', 'content': self.reply}, 'usage': {}}


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
async def service(tmp_path):
    store, settings = Store(tmp_path), Settings()
    store.upsert_scope({'id': 'web:default', 'auto_memory': False, 'allow_tools': False})
    store.save_persona({**store.get_persona('default'), 'system_prompt': '温暖自然的聊天伙伴。', 'profile': {}})
    model = Model(settings)
    chat = ChatService(store, settings, model)
    try:
        yield store, model, chat
    finally:
        await chat.close()
        store.close()


@pytest.mark.anyio
async def test_recent_picture_descriptions_only_change_history_prompts(service, monkeypatch):
    store, _, chat = service
    scope = store.upsert_scope({'id': 'qq:group:202'})
    pictures = [store.add_message(scope['id'], '102', 'user', '[图片]') for _ in range(5)]
    other = store.add_message(scope['id'], '102', 'user', '看看')
    answer = store.add_message(scope['id'], 'assistant', 'assistant', '看到了')
    current = store.add_message(scope['id'], '102', 'user', '刚才那张图呢')
    history = [*pictures, other, answer, current]
    original = deepcopy(history)

    def context():
        prompts = chat._context(scope, '102', current['content'], [], [], [], current['id'], {}, history=history)
        return [m['content'] for m in prompts if m['role'] in ('user', 'assistant')]

    monkeypatch.setattr(chat, 'image_captions', None)
    baseline = context()
    monkeypatch.setattr(chat, 'image_captions', {})
    assert context() == baseline
    captions = {m['id']: [f'小猫{i}', '小狗'] for i, m in enumerate(pictures)}
    captions.update({answer['id']: ['回复配图'], current['id']: ['本轮图片']})
    monkeypatch.setattr(chat, 'image_captions', captions)
    expected = baseline.copy()
    for i in range(1, 5):
        expected[i] += f'\n【图片描述 · 系统生成，可能不准确】小猫{i}；小狗'
    assert context() == expected
    assert history == original
    assert store.get_message(pictures[-1]['id'])['content'] == '[图片]'


@pytest.mark.anyio
async def test_reply_is_stored_without_a_copied_label(service):
    store, model, chat = service
    model.reply = '【历史消息 · 接收，发送时间未知：2026-11-19T10:27:00+08:00】\n……笨蛋，还硬气起来了\n\n再盯我瞪回去啊'
    result = await chat.respond('web:default', 'owner', '盯着看')
    assert store.get_message(result['message_id'])['content'] == '……笨蛋，还硬气起来了\n\n再盯我瞪回去啊'


@pytest.mark.anyio
async def test_a_label_stored_earlier_does_not_reach_the_next_prompt(service):
    store, model, chat = service
    question = store.add_message('web:default', 'owner', 'user', '🌰思考能力好像不行')
    store.add_message('web:default', 'assistant', 'assistant', '【接收】\n哈？我思考能力怎么就不行了……', source_ids=[question['id']])
    await chat.respond('web:default', 'owner', '那你说说')
    prompt = '\n'.join(str(message['content']) for message in model.calls[-1][0])
    assert '哈？我思考能力怎么就不行了' in prompt and '【接收】' not in prompt


@pytest.mark.anyio
@pytest.mark.parametrize('scope_id', ['qq:group:202', 'qqofficial:group:202', 'qq:private:101'])
async def test_history_reply_targets_follow_sources(service, monkeypatch, scope_id):
    store, _, chat = service
    scope = store.upsert_scope({'id': scope_id})
    first = store.add_message(scope_id, '1070024323', 'user', '早', sender_name='【斑】[鸠]\n')
    second = store.add_message(scope_id, '102', 'user', '你好', nickname='阿米娅')
    again = store.add_message(scope_id, '102', 'user', '还在吗')
    reply = store.add_message(scope_id, 'assistant', 'assistant', '早呀', source_ids=[first['id']])
    merged = store.add_message(scope_id, 'assistant', 'assistant', '都在呀',
                               source_ids=[first['id'], second['id'], again['id']])
    monkeypatch.setattr('shiori.chat.message_time_label',
                        lambda m, settings: '【历史消息 · 发送：12-17 21:03】' if m == reply else '')
    prompts = chat._context(scope, '102', '在吗', [], [], [], 'current', {},
                            history=[first, second, again, reply, merged])
    answers = [m['content'] for m in prompts if m['role'] == 'assistant']
    if scope_id.startswith('qq:private:'):
        assert answers == ['【历史消息 · 发送：12-17 21:03】\n早呀', '都在呀']
        return
    target = f"回复 斑鸠（消息 {first['id'][:8]}）"
    assert answers == [f'【历史消息 · 发送：12-17 21:03 · {target}】\n早呀',
                       f"【历史消息 · {target}、阿米娅（消息 {second['id'][:8]}）】\n都在呀"]
    assert strip_context_labels(answers[1]) == '都在呀'


@pytest.mark.anyio
async def test_a_merged_group_round_is_told_not_to_write_asides_or_qq_numbers(service):
    store, _, chat = service
    scope = store.upsert_scope({'id': 'qq:group:202'})
    text = lambda group: '\n'.join(str(m['content']) for m in chat._context(
        scope, '42', '在吗', [], [], [], 'current', {}, history=[], group_request=group))
    merged = text({'originals': []})
    assert '不要写“（对着某人）”这类括号说明' in merged and '不要写出任何人的QQ号' in merged
    assert '（对着某人）' not in text(None)
    assert '按话题或问题顺序分段' in merged
    assert '不要用人名' in text(None) and '用对方的称呼开头' not in merged


def test_qq_salutation_preserves_actual_names_and_quotes():
    from shiori.chat import _address_pattern
    records = [dict(role='user',metadata=dict(sender_name=x)) for x in ('小林','A.B','今天')]
    pattern = _address_pattern(records, '在吗')
    assert pattern.sub('', '小林，在线。\n@A.B：我也看到了。') == '在线。\n我也看到了。'
    for line in ('这是小林的提议。', '“小林，早安”', '今天，天气很好。', 'AxB：保留', '小林'):
        assert pattern.sub('', line) == line
    assert _address_pattern(records, '请原样复述') is None


@pytest.mark.anyio
async def test_an_aside_stored_earlier_does_not_reach_the_next_prompt(service):
    store, model, chat = service
    question = store.add_message('web:default', 'owner', 'user', '你燃尽了吗')
    store.add_message('web:default', 'assistant', 'assistant', '（对着 1070000001）谁燃尽了啊！', source_ids=[question['id']])
    await chat.respond('web:default', 'owner', '那你说说')
    prompt = '\n'.join(str(message['content']) for message in model.calls[-1][0])
    assert '谁燃尽了啊！' in prompt and '对着' not in prompt and '1070000001' not in prompt
