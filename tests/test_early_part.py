"""The first message of a reply goes out while the model still writes the rest (early_part.py).

All transports and models here are local fixtures: the bridge's `send` is a list, and the model writes
its scripted pieces and waits wherever the script has an event.
"""
import asyncio
import io
import json
import random
from copy import deepcopy

import httpx
import pytest

from shiori import early_part
from shiori.chat import ChatService
from shiori.db import Store
from shiori.delivery import NOT_SENT, DeliveryLedger
from shiori.early_part import FirstPart, first_message, listener, listening, plain_answer, sends_early
from shiori.onebot import OneBotBridge
from shiori.output import output_config, prepare_reply, split_output
from shiori.provider import Provider
from shiori.runtime_logs import summary
from shiori.settings import DEFAULTS, Settings

GROUP, PRIVATE = 'qq:group:202', 'qq:private:101'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


class Answer(httpx.AsyncByteStream):
    """One streamed answer: text, raw deltas, events to wait for, and an error or a finish reason to end with."""

    def __init__(self, pieces):
        self.pieces = pieces

    async def __aiter__(self):
        finish = 'stop'
        for piece in self.pieces:
            if isinstance(piece, asyncio.Event):
                await piece.wait()
            elif isinstance(piece, Exception):
                raise piece
            elif isinstance(piece, tuple):
                finish = piece[0]
            else:
                if isinstance(piece, dict):
                    finish = 'tool_calls'
                yield self.event(piece if isinstance(piece, dict) else {'content': piece})
        yield self.event({}, finish)
        yield b'data: [DONE]\n\n'

    @staticmethod
    def event(delta, finish=None):
        return ('data: ' + json.dumps({'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}, ensure_ascii=False) + '\n\n').encode()


def call(name, **arguments):
    return {'tool_calls': [{'index': 0, 'id': 'call-1', 'type': 'function',
                            'function': {'name': name, 'arguments': json.dumps(arguments, ensure_ascii=False)}}]}


class Bot:
    """The real chat service, conversation flow and QQ bridge around the scripted model."""

    def __init__(self, tmp_path, monkeypatch):
        self.settings, self.store = Settings(tmp_path), Store(tmp_path)
        self.settings.update({
            'model': {'base_url': 'https://fixture.invalid/v1', 'model': 'fixture', 'api_key': 'fixture-key'},
            'onebot': {'enabled': True, 'chat_policy': 'blacklist', 'access_token': 'fixture-onebot-token'},
            'debounce': {'enabled': False}, 'stickers': {'enabled': False},
            'output': {'send_early': True, 'interval_ms': 0}, 'memory': {'organization_enabled': False}})
        for scope in (GROUP, PRIVATE):
            self.store.upsert_scope({'id': scope, 'auto_memory': False, 'plan_enabled': False, 'cooldown_seconds': 0})
        self.script, self.requests, self.sent, self.results = [], [], [], []

        async def handler(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Answer(self.script.pop(0)))
        original = httpx.AsyncClient
        monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: original(transport=httpx.MockTransport(handler), **kw))
        self.chat = ChatService(self.store, self.settings, Provider(self.settings, self.store))
        self.bridge = OneBotBridge(self.store, self.settings, self.chat)
        self.bridge._self_id, self.flow = '999', self.bridge._flow

        async def deliver(scope, text, *, metadata=None):
            result = self.results.pop(0) if self.results else True
            self.sent.append((text, dict(metadata or {}), scope))
            if isinstance(result, asyncio.Event):
                await result.wait()
                return True
            if isinstance(result, Exception):
                raise result
            return result
        self.bridge.send = self.bridge._send_part = deliver     # words, and pictures
        self.knows_the_model()

    def knows_the_model(self, *names):
        """As after an answer of these models that had no thoughts in it."""
        for name in names or ('fixture',):
            self.chat.provider._plain_writers.add(('default' if name == 'fixture' else name, name))

    async def say(self, text, *, user=101, number=None, scope=GROUP, at=True):
        self.number = getattr(self, 'number', 0) + 1
        group = scope == GROUP
        await self.bridge.handle_event({
            'post_type': 'message', 'message_type': 'group' if group else 'private', 'self_id': 999, 'user_id': user,
            **({'group_id': 202} if group else {}), 'message_id': number or self.number, 'sender': {'card': f'成员{user}'},
            'message': [*([{'type': 'at', 'data': {'qq': '999'}}] if group and at else []), {'type': 'text', 'data': {'text': text}}]}, wait=False)

    @property
    def texts(self):
        return [text for text, _, _ in self.sent]

    async def until(self, reached, seconds=20):
        async with asyncio.timeout(seconds):
            while not reached():
                await asyncio.sleep(.005)

    async def idle(self):
        await self.until(lambda: not self.flow._jobs and not self.flow._debounce_windows)

    def replies(self, scope=GROUP):
        return [item for item in self.store.list_messages(scope) if item['role'] == 'assistant']

    def events(self, *kinds):
        return [item['details'] for item in self.store.list_events(limit=200) if item['kind'] in kinds]

    def troubles(self):
        return [(item['kind'], item['message']) for item in self.store.list_events(limit=200)
                if 'error' in item['kind'] or item['kind'] in ('qq_suppressed', 'qq_output', 'qq_delivery')]

    def outbox(self):
        return [[part['status'] for part in record['parts']] for record in reversed(DeliveryLedger(self.store).list())]

    async def close(self):
        await self.bridge.stop()
        await self.chat.close()
        self.store.close()


@pytest.fixture
async def bot(tmp_path, monkeypatch, anyio_backend):
    bot = Bot(tmp_path, monkeypatch)
    yield bot
    await bot.close()


# --- a whole reply -------------------------------------------------------------------------------

@pytest.mark.anyio
@pytest.mark.parametrize('scope', [GROUP, PRIVATE])
async def test_the_first_message_goes_out_while_the_rest_is_written(bot, scope):
    more = asyncio.Event()
    bot.script = [['第一', '条。\n', '\n第', more, '二条。\n\n第三条。']]
    await bot.say('在吗', scope=scope)
    await bot.until(lambda: bot.sent)
    # Windows 3.11 can wake a timer one clock tick early. Keep a margin
    # above the 50 ms lower bound while the second part is still blocked.
    await asyncio.sleep(.1)
    assert bot.texts == ['第一条。'] and not bot.replies(scope)
    more.set()
    await bot.idle()
    assert bot.texts == ['第一条。', '第二条。', '第三条。'] and len(bot.requests) == 1
    [reply] = bot.replies(scope)
    assert reply['content'] == '第一条。\n\n第二条。\n\n第三条。' and 'cut_short' not in reply['metadata']
    assert reply['metadata']['reply_parts'] == bot.texts and 'original_reply' not in reply['metadata']
    assert {metadata['assistant_message_id'] for _, metadata, _ in bot.sent} == {reply['id']}
    assert [metadata['output_part'] for _, metadata, _ in bot.sent] == [
        {'index': 1, 'total': None}, {'index': 2, 'total': 3}, {'index': 3, 'total': 3}]
    assert bot.outbox() == [['confirmed'] * 3] and not bot.troubles()
    [timing] = bot.events('qq_reply_timing')
    assert timing['outcome'] == 'delivered' and timing['confirmed_parts'] == timing['total_parts'] == 3
    assert timing['early_ms'] >= 50 and timing['ingress_to_first_ms'] + 50 <= timing['ingress_to_complete_ms']
    assert not bot.flow._output_locks[scope].locked() and not bot.chat.social._deliveries


@pytest.mark.anyio
async def test_it_is_off_until_switched_on_and_a_chat_can_differ(bot):
    more = [asyncio.Event(), asyncio.Event()]
    bot.settings.update({'output': {'send_early': False}})
    bot.store.upsert_scope({'id': PRIVATE, 'output': {'send_early': True}})
    bot.script = [['一。\n\n二', more[0], '。'], ['三。\n\n四', more[1], '。']]
    await bot.say('在吗')
    await bot.until(lambda: bot.requests)
    await asyncio.sleep(.1)
    assert not bot.sent
    more[0].set()
    await bot.idle()
    await bot.say('在吗', scope=PRIVATE)
    await bot.until(lambda: len(bot.sent) == 3)
    more[1].set()
    await bot.idle()
    assert bot.texts == ['一。', '二。', '三。', '四。']
    timings = bot.events('qq_reply_timing')
    assert ['early_ms' in timing for timing in timings].count(True) == 1 and all('ingress_to_first_ms' in item for item in timings)


@pytest.mark.anyio
async def test_only_for_a_model_that_keeps_its_thoughts_out_of_its_answers(bot):
    """Some models close their thoughts without having opened them. Nothing tells them from an answer until then."""
    bot.chat.provider._plain_writers.clear()
    waits = [asyncio.Event() for _ in range(4)]
    bot.script = [['先想想。\n\n他在打招呼', waits[0], '。</think>你好。\n\n在的'], ['一。\n\n二', waits[1], '。'],
                  ['三。\n\n四', waits[2], '。'], ['<think>想。\n\n再想</think>五。\n\n六', waits[3], '。']]
    early = []
    for number, wait in enumerate(waits):
        sent = len(bot.sent)
        await bot.say('在吗')
        await bot.until(lambda: len(bot.requests) == number + 1)
        await asyncio.sleep(.1)
        early.append(bot.texts[sent:])
        wait.set()
        await bot.idle()
    # The first shows its thoughts; the second is the first plain answer, so the third is the first to go early.
    # Thoughts between two tags are recognised and never sent.
    assert early == [[], [], ['三。'], ['五。']]
    assert bot.texts == ['你好。', '在的', '一。', '二。', '三。', '四。', '五。', '六。']
    assert not bot.chat.provider._plain_writers     # the last answer had thoughts in it again


@pytest.mark.anyio
async def test_a_thought_that_was_sent_is_followed_by_the_whole_answer(bot):
    more = asyncio.Event()
    bot.script = [['先想想。\n\n他在打招呼', more, '。</think>你好。\n\n在的。']]
    await bot.say('在吗')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    assert bot.texts == ['先想想。', '你好。', '在的。'] and bot.replies()[0]['content'] == '先想想。\n\n你好。\n\n在的。'
    assert bot.troubles() == [('qq_output', '先发出的第一条与写完的回复对不上，写完的回复照常全部发送')]


# --- what ends a reply after its first message -----------------------------------------------------

@pytest.mark.anyio
async def test_another_line_of_the_same_person_waits_for_the_rest(bot):
    more = asyncio.Event()
    bot.script = [['一。\n\n二', more, '。'], ['好的。']]
    await bot.say('第一句', scope=PRIVATE)
    await bot.until(lambda: bot.sent)
    await bot.say('第二句', scope=PRIVATE)
    await asyncio.sleep(.05)
    more.set()
    await bot.idle()
    assert bot.texts == ['一。', '二。', '好的。'] and not bot.troubles()
    assert [reply['content'] for reply in bot.replies(PRIVATE)] == ['一。\n\n二。', '好的。']


@pytest.mark.anyio
@pytest.mark.parametrize('what', ['stop', 'recall', 'paused'])
async def test_a_reply_that_may_not_go_on_ends_with_what_was_sent(bot, what, monkeypatch):
    monkeypatch.setattr('shiori.model_stream.CHECK_INTERVAL_SECONDS', .01)
    more = asyncio.Event()
    bot.script = [['一。\n\n二', more, '。\n\n三。'], ['知道了。']]
    await bot.say('第一句', number=11)
    await bot.until(lambda: bot.sent)
    if what == 'stop':
        await bot.say('算了，不用回了', at=False)
    elif what == 'recall':
        await bot.bridge.handle_event({'post_type': 'notice', 'notice_type': 'group_recall', 'group_id': 202, 'self_id': 999,
                                       'user_id': 101, 'operator_id': 101, 'message_id': 11})
    else:
        bot.settings.update({'paused': True})
    more.set()
    await bot.idle()
    assert bot.texts == ['一。']                      # and no notice that something failed
    [reply] = bot.replies()
    assert reply['content'] == '一。' and reply['metadata']['cut_short'] is True and reply['metadata']['delivery_status'] == 'confirmed'
    assert reply['id'] == bot.sent[0][1]['assistant_message_id'] and reply['metadata']['source_ids']
    assert not bot.flow._output_locks[GROUP].locked() and not bot.chat.social._deliveries
    [timing] = bot.events('qq_reply_timing')
    assert timing['confirmed_parts'] == 1 and timing['outcome'] in ('suppressed', 'failed')


@pytest.fixture
def backup(bot):
    """A second model that answers when the first one fails."""
    def model(name, **more):
        return {'id': name, 'name': name, 'provider': 'fixture', 'base_url': 'https://fixture.invalid/v1', 'model': name,
                'api_key': 'fixture-key', 'enabled': True, 'tools': True, 'vision': False, 'stream_mode': 'on', **more}
    bot.settings.update({'providers': [model('main', timeout_fallback=True), model('backup')],
                         'routing': {'chat': 'main', 'fallback': ['backup']}})
    bot.knows_the_model('main', 'backup')
    return bot


@pytest.mark.anyio
@pytest.mark.parametrize('error', [httpx.ReadError('gone'), httpx.RemoteProtocolError('gone'), ('length',)])
async def test_a_model_that_breaks_off_leaves_what_it_had_finished(backup, error):
    """No other model takes over: its reply would begin again."""
    bot, more = backup, asyncio.Event()
    bot.script = [['一。\n\n二。\n\n三', more, '。\n\n四没有写', error]]
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    assert bot.texts == ['一。', '二。', '三。'] and len(bot.requests) == 1
    [reply] = bot.replies()
    assert reply['content'] == '一。\n\n二。\n\n三。' and bot.outbox() == [['confirmed'] * 3]
    assert ('qq_output', '第一条发出后模型中断，回复到已经写完的段落为止') in bot.troubles()
    [timing] = bot.events('qq_reply_timing')
    assert timing['outcome'] == 'delivered'


@pytest.mark.anyio
async def test_before_the_first_message_is_out_the_backup_answers_as_usual(backup):
    bot, more = backup, asyncio.Event()
    bot.script = [['旧的一。\n\n旧的二', more, httpx.ReadError('gone')], ['新的一。\n\n新的二。']]
    async with bot.flow._output_locks[GROUP]:           # somebody else's reply is going out
        await bot.say('讲讲')
        await bot.until(lambda: len(bot.requests) == 1)
        await asyncio.sleep(.05)
        more.set()
        await bot.until(lambda: len(bot.requests) == 2)
        await asyncio.sleep(.05)
    await bot.idle()
    assert bot.texts == ['新的一。', '新的二。'] and [reply['content'] for reply in bot.replies()] == ['新的一。\n\n新的二。']


@pytest.mark.anyio
async def test_the_content_filter_leaves_what_was_sent_and_takes_the_request_out(backup):
    bot, more = backup, asyncio.Event()
    bot.script = [['一。\n\n二。\n\n三', more, ('content_filter',)]]
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    assert bot.texts == ['一。'] and len(bot.requests) == 1
    [reply] = bot.replies()
    assert reply['content'] == '一。' and reply['metadata']['cut_short'] is True
    [rejected] = bot.events('reply_rejected')
    assert rejected['source_ids'] == reply['metadata']['source_ids']


@pytest.mark.anyio
async def test_closing_the_program_keeps_what_was_said(bot):
    bot.script = [['一。\n\n二', asyncio.Event(), '。']]
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent)
    await asyncio.sleep(.05)
    await bot.flow.close()
    assert [reply['content'] for reply in bot.replies()] == ['一。']
    assert not bot.flow._output_locks[GROUP].locked() and not bot.chat._active
    names = ('ConversationFlow', 'ChatService')
    assert not [task for task in asyncio.all_tasks() if any(name in repr(task.get_coro()) for name in names) and not task.done()]


# --- turns that answer several people ----------------------------------------------------------------

@pytest.fixture
async def merging(bot):
    bot.settings.update({'debounce': {'enabled': True, 'seconds': .2, 'direct_seconds': .2, 'max_wait_seconds': 2}})
    return bot


@pytest.mark.anyio
@pytest.mark.parametrize('user', [101, 102])
async def test_lines_that_follow_a_merged_turn_wait_for_the_rest(merging, user):
    bot, more = merging, asyncio.Event()
    bot.script = [['一。\n\n二', more, '。'], ['好的。']]
    await bot.say('第一句')
    await bot.say('我也问', user=102)
    await bot.until(lambda: bot.sent)
    await bot.say('再补一句', user=user)
    await asyncio.sleep(.4)
    assert bot.texts == ['一。']
    more.set()
    await bot.idle()
    assert bot.texts == ['一。', '二。', '好的。'] and not bot.troubles() and len(bot.requests) == 2
    first, second = bot.replies()
    assert len(first['metadata']['source_ids']) == 2 and len(second['metadata']['source_ids']) == 1


@pytest.mark.anyio
@pytest.mark.parametrize('result', [True, False])
async def test_a_merged_turn_is_not_answered_again_after_its_first_message(merging, result):
    """Taken back before anything was said, the turn is decided again for the others (test_recalled_messages)."""
    bot, more = merging, asyncio.Event()
    bot.results, bot.script = [result], [['一。\n\n二', more, '。'], ['给第二个人的。']]
    await bot.say('第一句', number=11)
    await bot.say('我也问', user=102)
    await bot.until(lambda: bot.sent)
    await bot.bridge.handle_event({'post_type': 'notice', 'notice_type': 'group_recall', 'group_id': 202, 'self_id': 999,
                                   'user_id': 101, 'operator_id': 101, 'message_id': 11})
    more.set()
    await bot.idle()
    assert bot.texts == ['一。'] and len(bot.requests) == 1
    assert [reply['content'] for reply in bot.replies()] == ['一。']
    assert bot.replies()[0]['metadata']['delivery_status'] == ('confirmed' if result else 'unknown')


# --- tools -----------------------------------------------------------------------------------------

@pytest.mark.anyio
async def test_a_tool_after_the_first_message_and_its_answer_follow(bot):
    more = asyncio.Event()
    bot.script = [['我算算。\n\n嗯', more, call('calculate', expression='12*8')], ['是 96。\n\n很简单吧。']]
    await bot.say('12 乘 8')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    assert bot.texts == ['我算算。', '是 96。', '很简单吧。'] and len(bot.requests) == 2
    [reply] = bot.replies()
    assert reply['content'] == '我算算。\n\n是 96。\n\n很简单吧。' and reply['metadata']['actions'][0]['ok'] is True
    assert bot.outbox() == [['confirmed'] * 3] and not bot.troubles()


@pytest.mark.anyio
async def test_words_that_come_with_a_tool_call_are_not_sent_once_the_call_begins(bot):
    first = asyncio.Event()
    bot.script = [['我算算。\n\n嗯', first, call('calculate', expression='12*8')], ['我算算。\n\n是 96。']]
    async with bot.flow._output_locks[GROUP]:
        await bot.say('12 乘 8')
        await bot.until(lambda: bot.requests)
        await asyncio.sleep(.05)
        first.set()
        await bot.until(lambda: len(bot.requests) == 2)
    await bot.idle()
    # Taken from the second answer; what the first one said beside the call is dropped, as without this.
    assert bot.texts == ['我算算。', '是 96。'] and bot.replies()[0]['content'] == '我算算。\n\n是 96。'


@pytest.mark.anyio
async def test_a_second_request_that_repeats_the_first_message_says_it_once(bot):
    more = asyncio.Event()
    bot.script = [['我算算。\n\n嗯', more, call('calculate', expression='12*8')], ['我算算。\n\n是 96。']]
    await bot.say('12 乘 8')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    assert bot.texts == ['我算算。', '是 96。']


@pytest.mark.anyio
async def test_a_failed_request_after_a_tool_says_so_after_the_first_message(bot):
    more = asyncio.Event()
    bot.script = [['我算算。\n\n嗯', more, call('calculate', expression='12*8')], [httpx.ReadError('gone')]]
    await bot.say('12 乘 8')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    assert bot.texts[0] == '我算算。' and bot.texts[1].startswith('模型未能继续整理答复') and len(bot.texts) == 2


@pytest.mark.anyio
async def test_a_sticker_follows_the_whole_reply(bot):
    from PIL import Image
    picture, more = io.BytesIO(), asyncio.Event()
    Image.new('RGB', (16, 16), 'red').save(picture, format='PNG')
    bot.settings.update({'stickers': {'enabled': True, 'send_probability': 0}})
    bot.chat.stickers.upload([('one.png', picture.getvalue())], '开心')
    [sticker] = bot.chat.stickers.page()['items']
    bot.chat.stickers.update(sticker['id'], {'clear': True, 'meaning': '高兴', 'category': '开心', 'tags': ['开心']})
    bot.script = [['给你。\n\n还', more, '有这个。', call('send_sticker', category='开心', meaning='高兴')]]
    await bot.say('发个表情包')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    await asyncio.gather(*list(bot.flow._sticker_jobs))
    assert bot.texts == ['给你。', '还有这个。', ''] and len(bot.requests) == 1
    assert bot.sent[2][1]['sticker']['id'] == sticker['id'] and bot.sent[2][1]['output_part'] == {'index': 3, 'total': 3}


# --- delivery --------------------------------------------------------------------------------------

@pytest.mark.anyio
@pytest.mark.parametrize('result, status, outcome', [
    (False, 'unknown', 'unknown'), (RuntimeError('gone'), 'unknown', 'unknown'), (NOT_SENT, 'pending', 'not_sent')])
async def test_a_first_message_that_did_not_arrive_for_certain_stops_the_reply(bot, result, status, outcome):
    bot.results = [result]
    bot.script = [['一。\n\n二。\n\n三。']]
    more = asyncio.Event()
    bot.script[0].insert(1, more)
    bot.script[0].insert(2, '\n\n四。')
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent)
    more.set()
    await bot.idle()
    assert bot.texts == ['一。'] and bot.outbox() == [[status, 'pending', 'pending', 'pending']]
    assert bot.replies()[0]['content'] == '一。\n\n二。\n\n三。\n\n四。'
    [timing] = bot.events('qq_reply_timing')
    assert timing['outcome'] == outcome and timing['confirmed_parts'] == 0
    assert not bot.flow._output_locks[GROUP].locked()


@pytest.mark.anyio
async def test_the_rest_waits_until_the_first_message_has_arrived(bot):
    arrived = asyncio.Event()
    bot.results = [arrived]
    bot.script = [['一。\n\n二', '。\n\n三。']]
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent and bot.replies())
    await asyncio.sleep(.05)
    assert bot.texts == ['一。'] and bot.replies()[0]['content'] == '一。\n\n二。\n\n三。'
    arrived.set()
    await bot.idle()
    assert bot.texts == ['一。', '二。', '三。'] and bot.outbox() == [['confirmed'] * 3]


@pytest.mark.anyio
@pytest.mark.parametrize('room, expected', [(1, ['一。\n二。\n三。\n四。']), (3, ['一。', '二。', '三。\n四。'])])
async def test_a_group_with_a_message_limit(bot, room, expected):
    """With room for one message it stays one; otherwise only what is left is folded."""
    more = asyncio.Event()
    bot.flow.send_room = lambda scope: room - len(bot.sent)
    bot.script = [['一。\n\n二。\n\n三', more, '。\n\n四。']]
    await bot.say('讲讲')
    await bot.until(lambda: bot.requests)
    await asyncio.sleep(.1)
    assert bot.texts == expected[:1 if room > 1 else 0]
    more.set()
    await bot.idle()
    assert bot.texts == expected


@pytest.mark.anyio
@pytest.mark.parametrize('hold, expected', [
    (10, ['一。', '二。', '主动的。']), (.05, ['一。', '主动的。', '二。'])])
async def test_nothing_else_is_sent_in_between_for_a_while(bot, monkeypatch, hold, expected):
    monkeypatch.setattr(early_part, 'HOLD_SECONDS', hold)
    more = asyncio.Event()
    bot.script = [['一。\n\n二', more, '。']]
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent)

    async def other():      # what a message of hers that answers nobody waits for
        async with bot.flow._output_locks[GROUP]:
            await bot.bridge.send(GROUP, '主动的。')
    waiting = asyncio.create_task(other())
    await asyncio.sleep(.2)
    more.set()
    await bot.idle()
    await waiting
    assert bot.texts == expected and not bot.flow._output_locks[GROUP].locked()


@pytest.mark.anyio
async def test_the_pause_before_the_second_message_counts_from_the_first(bot, monkeypatch):
    bot.settings.update({'output': {'interval_ms': 400}})
    slept, more, sleep = [], asyncio.Event(), asyncio.sleep

    async def record(seconds, *rest):
        if seconds > .1:
            slept.append(seconds)
        await sleep(0 if seconds > .1 else seconds, *rest)
    bot.script = [['一。\n\n二', more, '。\n\n三。']]
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent)
    await sleep(.2)
    monkeypatch.setattr('shiori.social.asyncio.sleep', record)
    more.set()
    await bot.until(lambda: len(bot.sent) == 3)
    monkeypatch.setattr('shiori.social.asyncio.sleep', sleep)
    await bot.idle()
    assert .1 < slept[0] <= .2 and slept[1] == .4


@pytest.mark.anyio
async def test_the_ids_and_unknown_total_are_understood_elsewhere(bot):
    more = asyncio.Event()
    bot.script = [['一。\n\n二', more, '。'], ['嗯。']]
    await bot.say('讲讲')
    await bot.until(lambda: bot.sent)
    # Somebody quotes the first message before the reply is stored.
    bot.store.add_event('qq_sent', 'QQ 消息已确认发送', scope_id=GROUP, platform_message_id='7001',
                        assistant_message_id=bot.sent[0][1]['assistant_message_id'], output_part=bot.sent[0][1]['output_part'])
    assert bot.bridge._reply_context(GROUP, '7001') == {'reply_to_bot': True}
    more.set()
    await bot.idle()
    assert bot.bridge._reply_context(GROUP, '7001')['reply_to_text'] == '一。 二。'
    assert summary('qq_sent', {'output_part': {'index': 1, 'total': None}}).startswith('第 1 段，后面的还在写')
    assert summary('qq_sent', {'output_part': {'index': 2, 'total': 3}}).startswith('第 2/3 段')
    assert '第一条 4.2s · 第一条比写完早 3.1s' in summary('qq_reply_timing', {'ingress_to_first_ms': 4200, 'early_ms': 3100})


# --- where the first message ends --------------------------------------------------------------------

def config(**output):
    return {'output': dict(DEFAULTS['output'], send_early=True, **output)}


@pytest.mark.parametrize('text, expected', [
    ('一。', None), ('一。\n\n', None), ('一。\n二。', None), ('一。\n\n二', '一。'), ('一。  \r\n \r\n二', '一。'),
    ('一。\n两行\n\n二', '一。\n两行'), ('```py\na = 1\n\nb = 2', None), ('看：\n```py\na = 1\n\nb = 2\n```\n\n懂了', '看：\n```py\na = 1\n\nb = 2\n```'),
    ('[看这里](https://fixture.invalid/a\n\nb', None), ('{"a": 1}\n\n二', None), ('[1]\n\n二', None), ('　一。　\n\n二', '一。')])
def test_a_first_message_ends_at_a_blank_line_outside_code_with_more_behind_it(text, expected):
    found = first_message(text.strip(), config())
    assert (found and found[1]['reply_parts'][0]) == expected


def test_limits_and_brackets_apply_to_the_first_message():
    assert first_message('（笑）\n\n一（挥手）。\n\n二', config(remove_parentheses=True))[1]['reply_parts'] == ['一。']
    assert first_message('一（没有\n\n关上）。\n\n二', config(remove_parentheses=True)) is None
    assert first_message('一（没有\n\n关上）。\n\n二', config())[0] == '一（没有'
    assert first_message('这一条（没有\n\n关上）。\n\n二', config(remove_parentheses=True, message_max_chars=3)) is None
    assert first_message('这一条' * 20 + '\n\n二', config(platform_max_chars=40)) is None
    assert first_message('这一条' * 20 + '\n\n二', config(message_max_chars=10))[1]['reply_parts'] == ['这一条这一条这一条…']


@pytest.mark.parametrize('output, expected', [
    ({}, True), ({'send_early': False}, False), ({'enabled': False}, False), ({'mode': 'length'}, False), ({'max_parts': 1}, False)])
def test_it_needs_replies_of_several_messages_cut_at_blank_lines(output, expected):
    assert sends_early({'output': {**config()['output'], **output}}) is expected
    assert sends_early({'output': {}}, {'output': {'send_early': True}}) is True


def test_with_more_paragraphs_than_messages_the_first_one_goes_alone():
    settings, reply = config(max_parts=4), '\n\n'.join('一。 二。 三。 四。 五。 六。'.split())
    part = FirstPart()
    part.cut = lambda text: first_message(text, settings)
    with listening(part):
        listener().start(True)
        listener().feed(reply)
        part.take()
        part.settle(True)
    rest, follows = part.rest(reply)
    parts = part.whole(rest, settings)['reply_parts']
    assert follows and len(parts) == 4 and parts[0] == '一。' and '\n\n'.join(parts) == reply
    assert prepare_reply(reply, settings)['reply_parts'][0] == '一。\n\n二。'       # as it is without it


def test_the_finished_reply_is_the_same_as_without_it():
    """However the text arrives: the first message is one the finished reply has too, and nothing is lost or said twice."""
    random.seed(20261223)
    pieces = ['好。', '（笑）', '真的吗', '\n', '\n\n', '\n \n', '```\ncode\n\nmore\n```', '`a`', 'https://fixture.invalid/x', '…', ' ', '（', '）',
              '[链接](https://fixture.invalid/(a))', '<think>想\n\n想</think>', '第二句，长一点的内容。']
    early = 0
    for _ in range(3000):
        settings = config(remove_parentheses=random.random() < .5, reply_max_chars=random.choice([0, 0, 12, 40]),
                          message_max_chars=random.choice([0, 0, 8]), max_parts=random.choice([2, 3, 8]))
        written = ''.join(random.choices(pieces, k=random.randint(1, 12)))
        part = FirstPart()
        clean = lambda text: early_part_clean(text)
        part.cut = lambda text: first_message(clean(text), settings)
        with listening(part):
            listener().start(True)
            for start in range(0, len(written), 3):
                listener().feed(written[start:start + 3])
                if part.state == 'ready':
                    part.take()
                    part.settle(True)
        reply = clean(written)
        plain = prepare_reply(reply, settings)
        if not part.close():
            continue
        early += 1
        rest, follows = part.rest(reply)
        assert follows, written
        whole = part.whole(rest, settings)
        assert whole['reply_parts'][0] == part.text and len(whole['reply_parts']) <= settings['output']['max_parts']
        assert split_output(whole['reply'], settings, reply_parts=whole['reply_parts']) == whole['reply_parts']
        unlimited = dict(settings['output'], max_parts=30, reply_max_chars=0, message_max_chars=0)
        paragraphs = len(prepare_reply(reply, {'output': unlimited})['reply_parts'])
        if paragraphs <= settings['output']['max_parts']:       # otherwise other paragraphs may share a message
            assert whole['reply_parts'] == plain['reply_parts'], written
            assert whole['output_adjustment'] == plain['output_adjustment']
        elif not settings['output']['reply_max_chars'] and not settings['output']['message_max_chars']:
            assert ''.join('\n\n'.join(whole['reply_parts']).split()) == ''.join(plain['reply'].split())
    assert early > 900


def early_part_clean(text):
    from shiori.output import strip_reasoning_blocks
    return strip_reasoning_blocks(text).strip()


def test_the_states_of_a_first_message():
    part = FirstPart()
    part.cut = lambda text: first_message(text, config())
    with listening(part):
        assert listener() is part
        part.start(False)
        part.feed('一。\n\n二')
        assert part.state == 'waiting'              # an unknown model
        part.start(True)
        part.feed('一。\n\n二')
        assert part.state == 'ready' and part.changed.is_set() and part.text == '一。'
        part.start(True)                            # another model was asked
        assert part.state == 'waiting' and not part.changed.is_set() and part.written == ''
        part.feed('三。\n\n四')
        part.stop()                                 # and calls a tool
        assert part.state == 'waiting'
        part.feed('\n\n五')
        assert part.state == 'waiting' and part.finished() == '三。\n\n四'
    assert listener() is None
    assert part.close() is False and part.state == 'closed' and part.changed.is_set()
    broken = FirstPart()
    broken.cut = lambda text: 1 / 0
    broken.start(True)
    broken.feed('一。\n\n二')
    broken.feed('\n\n三')
    assert broken.state == 'waiting' and broken.written == '一。\n\n二\n\n三'


def test_a_long_text_is_not_searched_for_ever():
    part, looks = FirstPart(), []
    part.cut = looks.append
    part.start(True)
    for _ in range(200):
        part.feed('一\n\n')
    assert len(looks) == early_part.MAX_LOOKS


def test_thoughts_are_told_by_their_tags():
    assert plain_answer('你好') and plain_answer('a < b')
    assert not plain_answer('想。</think>你好') and not plain_answer('<think>想</think>你好')
    assert plain_answer('写成 `</think>`') is False         # to be on the safe side


def test_the_switch_is_a_boolean(tmp_path):
    assert output_config(deepcopy(DEFAULTS))['send_early'] is False
    settings, store = Settings(tmp_path), Store(tmp_path)
    try:
        settings.update({'output': {'send_early': True}})
        assert settings.get()['output']['send_early'] is True
        with pytest.raises(ValueError, match='边写边发'):
            settings.update({'output': {'send_early': 1}})
        store.upsert_scope({'id': GROUP, 'output': {'send_early': False}})
        assert output_config(settings.get(), store.get_scope(GROUP))['send_early'] is False
        with pytest.raises(ValueError, match='send_early'):
            store.upsert_scope({'id': GROUP, 'output': {'send_early': 'yes'}})
        with pytest.raises(ValueError, match='send_early'):
            output_config({'output': {'send_early': 1}})
    finally:
        store.close()
