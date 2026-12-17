"""Poke (戳一戳) in QQ chats through NapCat.

NapCat reports a poke as a notice (notice_type=notify, sub_type=poke) naming
the member who poked (user_id) and the one poked (target_id). This extension

- answers a poke at her, as the `reply` setting says: poke back (group_poke or
  friend_poke, without a model; send_poke, the newer NapCat name, only when the
  connector answered that the first failed), or hand "（戳了戳你）" from that
  member into the normal reply flow as an @ of her, or either of the two at
  random ('mixed': `text_share` percent of answers in words), or nothing;
- with `tool` on, offers the chat model send_poke, which pokes the member the
  reply answers once the text has gone out.

Only pokes at her count: members poking each other, her own poke reported
back, and in a group a registered bot account (two bots would poke each other
forever) are ignored. One poke per member counts in MEMBER_SECONDS; a chat
answers at most once in CHAT_SECONDS and never in its quiet hours; `chance`
is the percent chance a counted poke is answered at all (before 'mixed'
picks how). `chats` limits all of this
to some chats. The official QQ bot has no pokes.
"""
from __future__ import annotations

import random
import re
import time

from shiori import social
from shiori.extension_host import ToolResult

POKE_TEXT = '（戳了戳你）'
MEMBER_SECONDS = 60.0
CHAT_SECONDS = 20.0
TIMEOUT = 5.0          # seconds to wait for the connector to answer a poke
HINT = ('你可以用 send_poke 戳一戳正在跟你说话的人（QQ 的戳一戳），它会在文字之后发出。'
        '想打个招呼、逗一逗对方，或者对方戳了你想戳回去时可以用；不要每次都戳。'
        '请直接调用工具，不要把工具调用写进回复文字里。')
SCHEMA = {'type': 'function', 'function': {
    'name': 'send_poke',
    'description': '戳一戳正在跟你说话的这个人（QQ 的“戳一戳”），会在文字回复之后发出；不要每次都戳。',
    'parameters': {'type': 'object', 'properties': {}}}}


def chats(text):
    """The chats the `chats` setting names; None when it names none (all chats)."""
    found = set()
    for line in re.split(r'[\s,，]+', str(text or '')):
        if re.fullmatch(r'\d{5,12}', line):
            found.add(f'qq:group:{line}')
        elif re.fullmatch(r'qq:(group|private):\d{5,12}', line):
            found.add(line)
    return found or None


def setup(ext):
    poked_at, answered_at = {}, {}      # (chat, member) -> when it counted; chat -> when it was answered
    ext.state['roll'] = random.random     # the chance and the 'mixed' draws; tests replace it

    def selected(scope_id, config):
        named = chats(config['chats'])
        return scope_id.startswith('qq:') and (named is None or scope_id in named)

    async def poke(scope_id, user_id):
        """Poke a member of this chat; True when the connector confirmed it."""
        qq, user_id = ext.qq, str(user_id)
        if qq is None or not user_id.isdigit():
            return False
        _, kind, target = scope_id.split(':')
        if kind == 'group':
            params = {'group_id': int(target), 'user_id': int(user_id)}
            attempts = (('group_poke', params), ('send_poke', params))
        elif user_id == target:
            params = {'user_id': int(user_id)}
            attempts = (('friend_poke', params), ('send_poke', params))
        else:
            return False       # a private chat pokes only the friend it is with
        tried, status = [], 'refused'
        for action, params in attempts:
            tried.append(action)
            result = await qq.action(scope_id, action, params, timeout=TIMEOUT)
            if result is None:
                status = 'unknown'   # it may have gone through: try nothing more
                break
            if result.get('status') == 'ok' and result.get('retcode', 0) == 0:
                ext.store.add_event('qq_poke', '戳一戳已发送', scope_id=scope_id, user_id=user_id, action=action)
                return True
        ext.store.add_event('qq_poke', '戳一戳没有得到回应，送达状态未知' if status == 'unknown' else '连接器拒绝了戳一戳',
                            scope_id=scope_id, user_id=user_id, actions=tried, delivery_status=status)
        return False

    async def poked(notice):
        if notice.kind != 'notify/poke' or str(notice.data.get('target_id', '')) != notice.self_id:
            return
        scope_id, user_id = notice.scope_id, notice.user_id
        config = ext.config()
        if user_id == notice.self_id or config['reply'] == 'off' or not selected(scope_id, config):
            return
        if ':group:' in scope_id and user_id in social.SocialEngine._bot_accounts(ext.settings.get()):
            return
        now = time.monotonic()
        if now - poked_at.get((scope_id, user_id), -float('inf')) < MEMBER_SECONDS:
            return
        poked_at[(scope_id, user_id)] = now
        while len(poked_at) > 1024:
            poked_at.pop(next(iter(poked_at)))
        if social._quiet(ext.store.get_scope(scope_id), ext.settings):
            return
        if now - answered_at.get(scope_id, -float('inf')) < CHAT_SECONDS:
            return
        if config['chance'] < 100 and ext.state['roll']() * 100 >= config['chance']:
            return
        answered_at[scope_id] = now
        while len(answered_at) > 512:
            answered_at.pop(next(iter(answered_at)))
        mode = config['reply']
        if mode == 'mixed':
            mode = 'reply' if ext.state['roll']() * 100 < config['text_share'] else 'poke'
        if mode == 'poke':
            await poke(scope_id, user_id)
        elif ext.qq is not None:
            await ext.qq.deliver(scope_id, user_id, POKE_TEXT, mention=True)

    def schema(turn):
        config = ext.config()
        if (not config['tool'] or turn.group or not str(turn.user_id).isdigit()
                or not selected(turn.scope_id, config) or ext.qq is None):
            return None
        return SCHEMA

    def handler(call):
        scope_id, user_id = call.scope_id, str(call.user_id)
        if ':private:' in scope_id and scope_id.split(':')[2] != user_id:
            raise ValueError('这个会话不能戳这个人')

        async def after_reply(sender):
            # A poke is not a message: it takes no output lock and no group send slot.
            config = ext.config()
            if config['tool'] and selected(scope_id, config):
                await poke(scope_id, user_id)

        return ToolResult({'ok': True, 'status': '文字发出之后会戳一下对方'}, after_reply=after_reply)

    ext.state.update(poke=poke, poked=poked, poked_at=poked_at, answered_at=answered_at)
    ext.on_notice(poked)
    ext.tool('send_poke', schema, handler, hint=HINT, queued=True)
