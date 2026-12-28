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
              AND (EXISTS (SELECT 1 FROM memories m WHERE m.scope_id=s.id AND m.status='active'
                          AND m.kind IN ('fact','preference'))
                   OR EXISTS (SELECT 1 FROM messages r WHERE r.scope_id=s.id AND r.role='assistant'))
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
        recent = db.execute("""SELECT json_extract(data,'$.content'), json_extract(data,'$.metadata.source_ids'),
                                      json_extract(data,'$.metadata.memory_ids'),json_extract(data,'$.metadata.generation.mood')
                               FROM messages WHERE scope_id=? AND role='assistant'
                                 AND coalesce(json_extract(data,'$.metadata.failure_feedback'),0)=0
                               ORDER BY created_at DESC,rowid DESC LIMIT 20""", (scope_id,)).fetchall()
        warnings = set()
        # Only use assigned references. No fuzzy matching against other chats' text.
        last_feeling = ''
        for content, refs, ids, feeling in recent:
            feeling = str(feeling or '')
            if feeling and last_feeling and (('很开心' in feeling and '很难过' in last_feeling) or
                                            ('很难过' in feeling and '很开心' in last_feeling)) and ':private:' in scope_id:
                warnings.add(('情绪变化', '相邻私聊回复的强烈情绪发生变化，请核对是否有对应事件'))
            last_feeling = feeling or ''
            line = str(content or '')
            if re.search(r'<think>|<tool_call>|作为(?:一名|一个)?(?:AI|人工智能)', line, re.I):
                warnings.add(('角色语气', '出现助手自述或内部标记，请核对原回复'))
            identity = re.fullmatch(r'(?:我叫|我的名字是)([一-龥A-Za-z]{2,10})[。！!]?', line)
            if identity and persona.get('name') and identity[1] != persona['name']:
                warnings.add(('角色身份', '自报姓名与当前人格名称不同，请核对昵称或人格切换'))
            if refs and isinstance(refs, str) and refs.startswith('[') and db.execute('select json_valid(?)',(refs,)).fetchone()[0]:
                cross = db.execute("SELECT 1 FROM messages WHERE id IN (SELECT value FROM json_each(?)) AND scope_id<>? LIMIT 1",
                                   (refs, scope_id)).fetchone()
                if cross:
                    warnings.add(('会话隔离', '直接消息来源包含其他会话，请检查引用范围'))
            if ids and isinstance(ids, str) and ids.startswith('[') and db.execute('select json_valid(?)',(ids,)).fetchone()[0]:
                missing = db.execute("SELECT 1 FROM json_each(?) x LEFT JOIN memories m ON m.id=x.value WHERE m.id IS NULL LIMIT 1",
                                     (ids,)).fetchone()
                if missing:
                    warnings.add(('记忆来源', '引用的记忆已不存在，可能在回复后被删除'))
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
    issues.extend({'label': label, 'user': '当前会话', 'examples': [text]} for label, text in sorted(warnings))
    return {'samples': len(recent), 'checked_at': now, 'count': len(issues), 'issues': issues[:20]}


def _revision(store, config):
    import hashlib
    with _reader(store) as db:
        personas = db.execute('SELECT data FROM personas ORDER BY id').fetchall()
        scopes = db.execute("SELECT id,json_extract(data,'$.persona_id'),json_extract(data,'$.model_id') FROM scopes ORDER BY id").fetchall()
    models = [(m.get('id'),m.get('model')) for m in config.get('providers', [])]
    material = (personas, scopes, models, config.get('routing'), config.get('model', {}).get('model'))
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).digest()


async def monitor(store, settings, latest):
    await asyncio.sleep(60)
    previous = None
    elapsed = 86400
    while True:
        try:
            config = settings.get()
            if not config.get('paused'):
                fingerprint = await asyncio.to_thread(_revision, store, config)
                if previous == fingerprint and elapsed < 86400:
                    await asyncio.sleep(300)
                    elapsed += 300
                    continue
                previous, elapsed = fingerprint, 0
                scopes = await asyncio.to_thread(_candidates, store)
                latest.clear()
                for scope_id in scopes:
                    if settings.get().get('paused'):
                        break
                    try:
                        result = await asyncio.to_thread(review, store, scope_id)
                        latest[scope_id] = {k: result[k] for k in ('checked_at', 'count', 'samples')}
                    except Exception as exc:
                        await asyncio.to_thread(store.add_exception, 'consistency_error', '会话检查未完成', exc,
                                                scope_id=scope_id)
                    await asyncio.sleep(.1)
        except Exception as exc:
            await asyncio.to_thread(store.add_exception, 'consistency_error', '人格一致性检查未完成', exc)
        await asyncio.sleep(300)
        elapsed += 300
