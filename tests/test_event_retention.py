"""Old diagnostic rows of the run log are deleted; state-carrying rows and the newest of each kind stay."""
import json
from datetime import datetime, timedelta, timezone

from shiori import retention
from shiori.db import Store
from shiori.retention import prune_events

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)


def put(store, kind, days_ago, **details):
    at = (NOW - timedelta(days=days_ago)).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    record = {'id': f'{kind}-{days_ago}-{len(details)}-{id(details)}', 'kind': kind, 'message': kind, 'details': details, 'created_at': at}
    with store._lock, store._conn:
        store._conn.execute('INSERT INTO events(id,created_at,kind,data) VALUES (?,?,?,?)',
                            (record['id'], at, kind, json.dumps(record, ensure_ascii=False)))
    return record['id']


def kinds(store):
    with store._lock:
        return sorted((row[0], row[1][:10]) for row in store._conn.execute('SELECT kind,created_at FROM events'))


def test_old_diagnostics_go_and_everything_else_stays(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, 'BATCH', 3)                        # several batches, cursor included
    store = Store(tmp_path)
    try:
        with store._lock, store._conn:
            store._conn.execute('DELETE FROM events')
        for days in (40, 39, 38, 37, 36, 35, 31):
            put(store, 'planner_timing', days)
        put(store, 'planner_timing', 5)
        put(store, 'chat_timing', 45)                                 # old, but the newest of its kind
        put(store, 'memory_cursor', 90, scope_id='qq:group:1', user_id='7')   # state: never pruned
        put(store, 'settings', 80)
        put(store, 'qq_outbox', 50, parts=[{'status': 'confirmed'}, {'status': 'failed'}])
        put(store, 'qq_outbox', 49, parts=[{'status': 'confirmed'}, {'status': 'pending'}])   # could still be sent
        put(store, 'qq_outbox', 2, parts=[{'status': 'confirmed'}])
        deleted = prune_events(store, now=NOW, pause=0)
        assert deleted == {'planner_timing': 7, 'qq_outbox': 1}
        left = kinds(store)
        assert [k for k in left if k[0] == 'planner_timing'] == [('planner_timing', '2026-12-26')]
        assert ('chat_timing', '2026-11-16') in left and ('memory_cursor', '2026-10-02') in left and ('settings', '2026-10-12') in left
        assert [k for k in left if k[0] == 'qq_outbox'] == [('qq_outbox', '2026-11-12'), ('qq_outbox', '2026-12-29')]
        assert prune_events(store, now=NOW, pause=0) == {}
    finally:
        store.close()


def test_the_list_never_holds_state_kinds():
    for kind in ('memory_cursor', 'settings', 'jargon_digest', 'mikubot_persona_seed_v1', 'qq_rate_limited', 'search_attempt'):
        assert kind not in retention.PRUNED_KINDS
    assert retention.RETENTION_DAYS >= 7                               # the statistics page reads up to seven days
