"""Read-only, local checks. Never send memories to a model or log their text."""
import asyncio
import json
import re
import sqlite3
from contextlib import closing
from collections import defaultdict

from .chat_prompts import speaker_relation
from .db import _memory_view, utc_now


def _reader(store):
    # A short WAL snapshot per chat keeps the shared writer lock free for live replies.
    return closing(sqlite3.connect(store.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=.25))


def _candidates(store):
    with _reader(store) as db:
        return [row[0] for row in db.execute("""
            SELECT id FROM scopes s
            WHERE coalesce(json_extract(s.data,'$.enabled'),1)=1
              AND EXISTS (SELECT 1 FROM memories m WHERE m.scope_id=s.id AND m.status='active'
                          AND m.kind IN ('fact','preference'))
        """)]


def review(store, scope_id):
    with _reader(store) as db:
        db.execute('BEGIN')
        row = db.execute('SELECT data FROM scopes WHERE id=?', (scope_id,)).fetchone()
        if not row:
            raise ValueError('会话不存在')
        scope = getattr(store, 'scope_resolver', lambda value: value)(json.loads(row[0]))
        row = db.execute('SELECT data FROM personas WHERE id=?', (scope.get('persona_id', 'default'),)).fetchone()
        persona = json.loads(row[0]) if row else {}
        memories = db.execute("""SELECT data FROM memories WHERE scope_id=? AND status='active'
                                 AND kind IN ('fact','preference') ORDER BY updated_at DESC, rowid DESC""",
                              (scope_id,)).fetchall()
        messages = []
        if memories and (scope_id.startswith('web:') or ':private:' in scope_id):
            messages = db.execute("""SELECT json_extract(data,'$.content') FROM messages
                                     WHERE scope_id=? AND role='assistant'
                                     AND coalesce(json_extract(data,'$.metadata.failure_feedback'),0)=0
                                     ORDER BY created_at DESC, rowid DESC LIMIT 5""", (scope_id,)).fetchall()
    replies = [text.strip() for (text,) in messages if isinstance(text, str)]
    now = utc_now()
    values = defaultdict(dict)
    labels = {'preferred_name': '称呼', 'reply_style': '语气', 'relationship': '关系',
              'birthday': '生日', 'residence_city': '居住地'}
    for (raw,) in memories:
        item = _memory_view(json.loads(raw))
        if (item.get('valid_to') and item['valid_to'] <= now) or (item.get('valid_from') or '') > now:
            continue
        prop = item.get('property')
        if not prop or prop in ('conversation_digest', 'memory_relation') or item['kind'] not in ('fact', 'preference'):
            continue
        user = str(item['user_id'])
        subject = item.get('subject') or user
        text = ' '.join(item['content'].split()).strip('。！')
        if prop in ('preferred_name', 'avoid_name'):
            text = re.sub(r'^(?:我?希望被称呼为|不要称呼我为|叫我)[：: ]*', '', text)
        if prop == 'relation':
            prop = 'relationship'
        values[user, subject, prop][text.casefold()] = text[:140]
        if prop == 'relationship' and (relation := speaker_relation(persona, scope_id, user)):
            name = relation['relation']
            if name not in text:
                values[user, subject, prop][name.casefold()] = '人格设置 · ' + name

    issues = []
    # A private conversation has a single addressee. Never attribute a group reply by guesswork.
    if values and (scope_id.startswith('web:') or ':private:' in scope_id):
        actor = 'owner' if scope_id.startswith('web:') else scope_id.rsplit(':', 1)[-1]
        for (user, _, prop), choices in values.items():
            if user != actor:
                continue
            if prop == 'avoid_name':
                for name, display in choices.items():
                    if name and any(re.match(re.escape(name) + r'[，,！!。？? ]', line.casefold()) for line in replies):
                        issues.append({'label': '称呼', 'user': user, 'examples': [display, '近期回复以禁用称呼开头']})
            if prop == 'reply_style' and any('希望回复简短' in s for s in choices):
                long_replies = sum(len(line) > 200 for line in replies)
                if long_replies >= 3:
                    issues.append({'label': '语气', 'user': user,
                                   'examples': ['希望回复简短', f'最近 {len(replies)} 条回复中有 {long_replies} 条超过 200 字']})
    for (user, subject, prop), variants in values.items():
        if prop == 'avoid_name':
            continue
        if prop == 'preferred_name':
            for name in variants.keys() & values.get((user, subject, 'avoid_name'), {}).keys():
                issues.append({'label': '称呼', 'user': user, 'examples': [variants[name], '同时列为禁用称呼']})
        if len(variants) > 1:
            issues.append({'label': labels.get(prop, '长期记忆 · ' + prop), 'user': user,
                           'examples': list(variants.values())[:3]})
    return {'checked_at': now, 'count': len(issues), 'issues': issues[:20]}


async def monitor(store, settings, latest):
    await asyncio.sleep(60)
    while True:
        try:
            if not settings.get().get('paused'):
                scopes = await asyncio.to_thread(_candidates, store)
                latest.clear()
                for scope_id in scopes:
                    if settings.get().get('paused'):
                        break
                    try:
                        result = await asyncio.to_thread(review, store, scope_id)
                        latest[scope_id] = {k: result[k] for k in ('checked_at', 'count')}
                    except Exception as exc:
                        await asyncio.to_thread(store.add_exception, 'consistency_error', '会话检查未完成', exc,
                                                scope_id=scope_id)
                    await asyncio.sleep(.1)
        except Exception as exc:
            await asyncio.to_thread(store.add_exception, 'consistency_error', '人格一致性检查未完成', exc)
        await asyncio.sleep(24 * 3600)
