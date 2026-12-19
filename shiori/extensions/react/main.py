"""Emoji reactions (贴表情) on group messages she does not answer in words.

The Planner reads each message anyway; while this extension is on and due in
that group, its request gets one more field listing the emoji names below. If
the decision is not to speak and it named one, the host calls `react`, which
puts it on the message (set_msg_emoji_like, NapCat's name for it). No model
request is added, and nothing is offered to the Planner otherwise.

A group gets at most one reaction in `minutes`, offered with `chance` percent
probability, never in its quiet hours and never to a registered bot account.
QQ has reactions only in groups. What she reacted to is in the run log, not
in the conversation.
"""
from __future__ import annotations

import random
import re
import time

from shiori import social
from shiori.extension_host import named_chats

TIMEOUT = 5.0          # seconds to wait for the connector
MAX_EMOJIS = 24


def emojis(text):
    """{name: emoji ID} from the `emojis` setting; lines that are not "name ID" are left out."""
    found = {}
    for line in str(text or '').splitlines():
        match = re.fullmatch(r'\s*([^\s，,、"\\]{1,12})[\s，,]+(\d{1,7})\s*', line)
        if match and len(found) < MAX_EMOJIS:
            found.setdefault(match[1], match[2])
    return found


def setup(ext):
    reacted_at = {}                       # chat -> when it last got one
    ext.state['roll'] = random.random     # tests replace it

    def due(scope_id, config):
        return time.monotonic() - reacted_at.get(scope_id, -float('inf')) >= config['minutes'] * 60

    def offer(message):
        config, scope_id = ext.config(), message.scope_id
        named = named_chats(config['chats'])
        if (not scope_id.startswith('qq:group:') or (named is not None and scope_id not in named)
                or ext.qq is None or not due(scope_id, config)
                or message.user_id in social.SocialEngine._bot_accounts(ext.settings.get())
                or social._quiet(ext.store.get_scope(scope_id), ext.settings)
                or ext.state['roll']() * 100 >= config['chance']):
            return None
        return list(emojis(config['emojis']))

    async def react(message, name):
        config = ext.config()
        emoji = emojis(config['emojis']).get(name)
        if emoji is None or ext.qq is None or not due(message.scope_id, config):
            return
        reacted_at[message.scope_id] = time.monotonic()      # also when it fails: no retry on every message
        while len(reacted_at) > 512:
            reacted_at.pop(next(iter(reacted_at)))
        result = await ext.qq.action(message.scope_id, 'set_msg_emoji_like',
                                     {'message_id': message.platform_id, 'emoji_id': emoji, 'set': True}, timeout=TIMEOUT)
        sent = result is not None and result.get('status') == 'ok' and result.get('retcode', 0) == 0
        ext.store.add_event('qq_reaction', '给消息贴了表情' if sent else '贴表情没有得到回应，是否贴上未知' if result is None
                            else '连接器拒绝了贴表情', scope_id=message.scope_id, user_id=message.user_id, emoji=name,
                            emoji_id=emoji, source_ids=[message.id],
                            delivery_status='sent' if sent else 'unknown' if result is None else 'refused')

    ext.state.update(offer=offer, react=react, reacted_at=reacted_at)
    ext.on_quiet(offer, react)
