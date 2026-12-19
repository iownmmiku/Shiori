"""Old diagnostic rows of the run log are deleted after RETENTION_DAYS.

The events table kept every row since the first start (572 MB on the server
on 2026-11-30, growing about 2.5 MB a day), nearly all of it per-message
diagnostics. Only the kinds in PRUNED_KINDS are deleted, never the newest row
of a kind, and an outbox record only once none of its parts is still pending
or sending. Kinds that carry state (memory cursors, first-start markers,
settings and update records, the jargon digest, ...) are not in the list.
The statistics page reads at most seven days. Freed pages are reused by
SQLite; the file itself only shrinks after a VACUUM, which is left to the
owner.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from datetime import datetime, timedelta, timezone

RETENTION_DAYS = 30
FIRST_DELAY_SECONDS = 120.0
INTERVAL_SECONDS = 6 * 3600.0
BATCH = 500
PRUNED_KINDS = (
    'planner_timing', 'planner_local_skip', 'planner_prescreen', 'planner_error', 'planner_format_retry',
    'qq_debounce', 'qq_followup', 'qq_ingress', 'qq_sent', 'qq_delivery', 'qq_output', 'qq_reply_timing', 'qq_outbox',
    'chat_timing', 'model_output_budget', 'memory_use', 'memory_extract_attempt', 'memory_extract_result',
    'loop_stall', 'link_unread')


def _finished(data):
    """An outbox record none of whose parts can still be sent."""
    try:
        parts = (json.loads(data).get('details') or {}).get('parts') or []
    except (ValueError, TypeError, AttributeError):
        return False
    return all(isinstance(part, dict) and part.get('status') not in ('pending', 'sending') for part in parts)


def prune_events(store, *, now=None, days=RETENTION_DAYS, pause=0.02):
    """Delete pruned kinds older than `days`, BATCH rows per lock hold. Returns {kind: deleted}."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    deleted = {}
    for kind in PRUNED_KINDS:
        cursor = ('', 0)
        while True:
            with store._lock, store._conn:
                newest = store._conn.execute('SELECT rowid FROM events WHERE kind=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
                                             (kind,)).fetchone()
                columns = 'rowid,created_at,data' if kind == 'qq_outbox' else 'rowid,created_at'
                rows = store._conn.execute(
                    f'SELECT {columns} FROM events WHERE kind=? AND created_at<? AND (created_at>? OR (created_at=? AND rowid>?)) '
                    'ORDER BY created_at,rowid LIMIT ?', (kind, cutoff, cursor[0], cursor[0], cursor[1], BATCH)).fetchall()
                doomed = [row[0] for row in rows if row[0] != (newest[0] if newest else None)
                          and (kind != 'qq_outbox' or _finished(row[2]))]
                if doomed:
                    store._conn.executemany('DELETE FROM events WHERE rowid=?', [(rowid,) for rowid in doomed])
            if doomed:
                deleted[kind] = deleted.get(kind, 0) + len(doomed)
            if len(rows) < BATCH:
                break
            cursor = (rows[-1][1], rows[-1][0])
            time.sleep(pause)   # let the service's own reads take the lock between batches
    return deleted


class EventRetention:
    """Runs prune_events off the event loop, a while after start and then every INTERVAL_SECONDS."""

    def __init__(self, store):
        self.store, self._task = store, None

    async def start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _loop(self):
        await asyncio.sleep(FIRST_DELAY_SECONDS)
        while True:
            try:
                deleted = await asyncio.to_thread(prune_events, self.store)
                if deleted:
                    self.store.add_event('event_retention', f'清理了 {RETENTION_DAYS} 天前的运行日志',
                                         deleted=sum(deleted.values()), kinds=deleted)
            except asyncio.CancelledError:
                raise
            except Exception as exc:    # housekeeping only; never stops the service
                self.store.add_exception('event_retention_error', '清理旧运行日志未完成，稍后重试', exc)
            await asyncio.sleep(INTERVAL_SECONDS)
