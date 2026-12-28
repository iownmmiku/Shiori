"""Local filters for bounded automatic learning. Manual review is unaffected."""
import re
from .timezones import day_bounds


def only_reactions(records):
    return bool(records) and all(
        not any((r.get('metadata') or {}).get(k) for k in
                ('images', 'attachments', 'reply_to_id', 'forwarded', 'quote', 'reply_to_bot'))
        and re.fullmatch(r'(?:哈{2,}|[!！。~～…]{2,})[!！。~～…]*', (r.get('content') or '').strip())
        for r in records)


def compact_context(lines):
    """The full originals follow separately. Keep order, ids and nearby answers."""
    members = [i for i, line in enumerate(lines) if line['from'] == 'member']
    if not members:
        return lines
    others = sorted((i for i, line in enumerate(lines) if line['from'] != 'member'),
                    key=lambda i: (min(abs(i-j) for j in members), -i))
    keep = set(others[:max(8, min(20, len(members)*2))])
    result = []
    for i, line in enumerate(lines):
        if i in keep:
            result.append(line)
        elif line['from'] == 'member':
            # A short pointer keeps the conversation readable without repeating long posts.
            result.append(dict(line, content=line['content'][:64]))
    return result


def batch_ready(waiting, scope, items, minimum, now):
    if not items:
        waiting.pop(scope, None)
        return False
    if len(items) >= minimum or any(x['explicit'] for x in items) or now - waiting.setdefault(scope, now) >= 900:
        waiting.pop(scope, None)
        return True
    return False


def reserve_learning(store, settings, scope, terms):
    limit = settings.get().get('tuning', {}).get('jargon_daily', 90)
    start, end = day_bounds(settings)
    with store._lock:
        used = store._conn.execute("SELECT count(*) FROM events WHERE kind='jargon_batch' "
                                   "AND created_at>=? AND created_at<?", (start, end)).fetchone()[0]
        if used >= limit:
            return False
        store.add_event('jargon_batch', '自动黑话学习批次', scope_id=scope, terms=terms)
        return True


def planner_context(payload):
    """Compress only distant, unaddressed chatter. Keep targets and active speakers intact."""
    history = payload['history']
    if len(history) <= 8:
        return payload
    pinned = {payload.get('current_reply_to_source_id')}
    participants = {payload.get('current_from'), '你', *payload.get('current_to', [])}
    keep = [item for item in history[:-8] if item['id'] in pinned or item.get('to')
            or item.get('from') in participants or item.get('images')]
    return dict(payload, history=keep + history[-8:])


def jargon_examples(candidate, automatic):
    rows = candidate['messages'][-6:]
    if not automatic or candidate['explicit'] or len(rows) <= 3:
        return rows
    # Keep original source IDs and speaker diversity. No synthetic quotations.
    selected = [rows[-1]]
    for field in ('user_id', 'content', 'id'):
        for row in reversed(rows[:-1]):
            if all(row[field] != item[field] for item in selected):
                selected.append(row)
                if len(selected) == 3:
                    return [item for item in rows if item in selected]
    return rows
