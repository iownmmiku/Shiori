"""What the nightly re-checks share (夜间复核): records that wait for the owner are read again by the memory model.

memory_recheck.py does it for memories and jargon_recheck.py for slang. Each says what is waiting, what
the model reads about it, how its answer is understood and what may not be decided without the owner.
Here is the rest: a few records per request, what to do when the model refuses or fails, one run at a
time, the nightly start, and a mark (`recheck`) on every record so that a run can be taken back.

A record is approved, turned down, or left to the owner and then not asked about again. Turning one
down never blocks the lines it came from: a member's own words stay usable for everything else.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections import Counter
from datetime import datetime, timezone

from .provider import ProviderBudgetExceededError, ProviderContentFilterError, ProviderError, ProviderOutputBudgetError
from .timezones import config_zone, day_bounds


class UnreadableReply(ValueError):
    """The model answered, but not in a way that decides anything."""


def utc_now():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


class Recheck:
    """One run at a time; `state` is what the API reports about it."""

    NAME = ''                       # the purpose of its requests; its events are NAME_run, NAME_error and NAME_revert
    SECTION = ''                    # settings with `recheck_enabled` and `review_mode`
    TABLE = ''
    PENDING = "status='pending'"    # which rows of TABLE wait at all
    INSTRUCTION = ''
    OUTCOMES = {'yes': 'approved', 'no': 'archived'}            # a verdict that is not here leaves the record to the owner
    STATUSES = {'approved': 'active', 'archived': 'archived', 'left': 'pending'}
    COUNTED = ('approved', 'archived', 'left')                  # outcomes, and verdicts of _triage worth their own number
    TEXTS = {}                      # manual, run, error, item_error, revert, unreadable

    BATCH = 6
    CALLS_PER_RUN = 60              # a longer backlog continues the next night
    HOUR = 4                        # the nightly run starts at this local hour or later
    MAX_TOKENS = 4000               # the answer takes about 300; the rest is for a model that thinks first
    REQUEST_CHARS = 40000           # one request at most
    MAX_FAILURES = 3                # in a row: the service or the model is not up to it now, leave the rest for the next night
    FIRST_DELAY_SECONDS = 150.0
    INTERVAL_SECONDS = 900.0

    def __init__(self, chat):
        self.chat, self.store = chat, chat.store
        self._loop_task = self._run_task = None
        self.state = {'status': 'idle'}

    # What each kind of record needs

    def _allowed(self, scope_id):
        """Whether this chat's lines may be read by the model now."""
        raise NotImplementedError

    def _triage(self, item, now):
        """(verdict, reason) for a record that needs no model, else None."""
        return None

    def material(self, items):
        """(the records whose own lines are still there, what the model reads about them, a snapshot of those lines)."""
        raise NotImplementedError

    @classmethod
    def verdicts(cls, text, blocks):
        """{number: (verdict, reason)} from a reply; UnreadableReply when nothing in it can be used."""
        raise NotImplementedError

    def _object(self, record):
        """Why an approved record has to stay with the owner after all, '' when nothing speaks against it."""
        return ''

    def _write(self, record):
        raise NotImplementedError

    # What is waiting

    def waiting(self):
        """Records nobody has looked at since they were made, newest first."""
        with self.store._lock:
            rows = self.store._conn.execute(
                f"SELECT data FROM {self.TABLE} WHERE {self.PENDING} AND json_extract(data,'$.automatic')=1 "
                "AND json_extract(data,'$.recheck') IS NULL ORDER BY created_at DESC, rowid DESC").fetchall()
        return [item for item in (json.loads(row[0]) for row in rows) if item.get('source_ids') and not item.get('pinned')]

    def summary(self):
        """What the page shows: how many wait, how many more in chats it may not read (`closed`), how many are left
        to the owner, and the last run."""
        config = self.chat.settings.get()
        with self.store._lock:
            chats = self.store._conn.execute(
                "SELECT scope_id, SUM(fresh), COUNT(*)-SUM(fresh) FROM (SELECT scope_id, json_extract(data,'$.automatic') IS 1 "
                f"AND json_extract(data,'$.recheck') IS NULL AS fresh FROM {self.TABLE} WHERE {self.PENDING}) GROUP BY scope_id").fetchall()
            row = self.store._conn.execute(
                'SELECT data FROM events WHERE kind=? ORDER BY created_at DESC, rowid DESC LIMIT 1', (self.NAME + '_run',)).fetchone()
            event = json.loads(row[0]) if row else None
            last = {'at': event['created_at'], **event.get('details', {})} if event else None
            if last:
                last['reverted'] = bool(self.store._conn.execute(
                    "SELECT 1 FROM events WHERE kind=? AND json_extract(data,'$.details.run_id')=? LIMIT 1",
                    (self.NAME + '_revert', last.get('run_id'))).fetchone())
        closed = 0 if config.get('paused') else sum(fresh for scope_id, fresh, _ in chats if fresh and not self._allowed(scope_id))
        return {'enabled': bool(config[self.SECTION].get('recheck_enabled')), 'closed': closed,
                'waiting': sum(fresh for _, fresh, _ in chats) - closed, 'left': sum(left for *_, left in chats),
                'state': dict(self.state), 'last': last}

    # Asking the model

    async def ask(self, items, blocks, snapshot):
        """{record id: (verdict, reason)} for one request."""
        scope_id = items[0]['scope_id']

        def current():
            return (snapshot is not None and self._allowed(scope_id)
                    and self.store.message_source_snapshot_current(scope_id, snapshot))
        result = await self.chat.provider.complete(
            [{'role': 'system', 'content': self.INSTRUCTION},
             {'role': 'user', 'content': json.dumps(blocks, ensure_ascii=False)}],
            purpose=self.NAME, scope_id=scope_id, max_tokens=self.MAX_TOKENS, before_send=current)
        found = self.verdicts(result.get('content'), blocks)
        return {items[number - 1]['id']: answer for number, answer in found.items()}

    @classmethod
    def entries(cls, text):
        """The JSON list a reply holds."""
        from .chat import extraction_json
        try:
            found = extraction_json(text or '')
        except ValueError as exc:
            raise UnreadableReply(cls.TEXTS['unreadable']) from exc
        return found if isinstance(found, list) else []

    def _room(self):
        """How long the records and lines of one request may be: the configured limit leaves out the instruction."""
        limit = self.chat.settings.get().get('context', {}).get('max_input_chars', 80000)
        return min(self.REQUEST_CHARS, limit - len(self.INSTRUCTION) - 500)

    async def _attempt(self, items, blocks, snapshot):
        """(answers, None, None), or ({}, trouble, exception). The trouble is about what was asked when it is
        'refused' (by the content filter, or too long to send) or 'request' (rejected, cut off, unreadable);
        otherwise it is 'service', 'budget', or 'withdrawn' when the lines or the consent went meanwhile."""
        if len(json.dumps(blocks, ensure_ascii=False)) > self._room():
            return {}, 'refused', None
        self.state['calls'] += 1
        try:
            return await self.ask(items, blocks, snapshot), None, None
        except (ProviderError, UnreadableReply) as exc:
            if getattr(exc, 'local', False):
                trouble = 'withdrawn'
            elif isinstance(exc, ProviderBudgetExceededError):
                trouble = 'budget'
            elif isinstance(exc, ProviderContentFilterError):
                trouble = 'refused'
            elif isinstance(exc, (ProviderOutputBudgetError, UnreadableReply)) or getattr(exc, 'status_code', None) in (400, 413, 422):
                trouble = 'request'
            else:
                trouble = 'service'
            return {}, trouble, exc

    # Acting on the answer

    def settle(self, run_id, item, verdict, reason='', withheld=frozenset()):
        """Write what was decided about one record. Returns the outcome, and None when it changed since it
        was read or its own lines were withdrawn: it is looked at again next time."""
        with self.store._lock, self.store._conn:
            row = self.store._conn.execute(f'SELECT data FROM {self.TABLE} WHERE id=?', (item['id'],)).fetchone()
            record = json.loads(row[0]) if row else None
            if not record or record.get('version') != item.get('version') or record.get('status') != 'pending' or record.get('recheck'):
                return None
            if withheld.intersection(record['source_ids']):
                return None
            if verdict == 'yes':
                objection = self._object(record)
                if objection:
                    verdict, reason = 'unsure', objection
            outcome = self.OUTCOMES.get(verdict, 'left')
            now, version = stamp(utc_now()), record['version'] + 1
            record.update(status=self.STATUSES[outcome], version=version, updated_at=now,
                          recheck={'run_id': run_id, 'at': now, 'outcome': outcome, 'version': version, 'reason': reason})
            self._write(record)
            return outcome

    def _settle_all(self, run_id, answers):
        """[(record, verdict, reason)] -> how many of each outcome. One short transaction per record, so
        that a chat never waits for the whole list; what is withheld is read once per chat (it scans)."""
        counts, withheld = Counter(), {}
        for item, verdict, reason in answers:
            scope_id = item['scope_id']
            if scope_id not in withheld:
                withheld[scope_id] = self.store.withheld_messages(scope_id)
            counts[self.settle(run_id, item, verdict, reason, withheld[scope_id]) or 'changed'] += 1
        return counts

    # A run

    def _check(self):
        """Raises when a run cannot start now; the text is shown on the page."""
        config = self.chat.settings.get()
        if self.state.get('status') == 'running' or self._run_task and not self._run_task.done() and self._run_task is not asyncio.current_task():
            raise ValueError('正在复核，请等这一轮结束')
        if config.get('paused'):
            raise ValueError('当前已暂停，请恢复运行后再复核')
        if config[self.SECTION].get('review_mode', 'automatic') != 'automatic':
            raise ValueError(self.TEXTS['manual'])

    def _sort(self, items):
        """({(verdict, reason): records that need no model}, [(newest, chat, up to BATCH records)] to ask about)."""
        now, settled, chats, allowed = stamp(utc_now()), {}, {}, {}
        for item in items:
            scope_id = item['scope_id']
            if scope_id not in allowed:
                allowed[scope_id] = self._allowed(scope_id)
            if not allowed[scope_id]:
                continue
            known = self._triage(item, now)
            if known:
                settled.setdefault(known, []).append(item)
            else:
                chats.setdefault(scope_id, []).append(item)
        requests = [(group[start].get('created_at') or '', scope_id, group[start:start + self.BATCH])
                    for scope_id, group in chats.items() for start in range(0, len(group), self.BATCH)]
        return settled, sorted(requests, key=lambda entry: entry[0], reverse=True)

    def _add(self, counts, done):
        for name in self.COUNTED:
            self.state[name] += counts[name]
        self.state['done'] += done

    async def run(self, *, automatic=False):
        """Go through what is waiting, at most CALLS_PER_RUN requests; returns the counts it recorded."""
        self._check()
        run_id = 'recheck-' + uuid.uuid4().hex[:12]
        self.state = {'status': 'running', 'run_id': run_id, 'started_at': stamp(utc_now()), 'automatic': automatic,
                      'total': 0, 'done': 0, **dict.fromkeys(self.COUNTED, 0), 'calls': 0, 'errors': 0}
        reasons, result = Counter(), 'stopped'
        try:
            items = await asyncio.to_thread(self.waiting)
            settled, queue = await asyncio.to_thread(self._sort, items)
            self.state['total'] = sum(map(len, settled.values())) + sum(len(group) for *_, group in queue)
            for (verdict, reason), group in settled.items():
                counts = await asyncio.to_thread(self._settle_all, run_id, [(item, verdict, reason) for item in group])
                self._add(counts, len(group))
                if verdict in self.COUNTED:
                    self.state[verdict] += len(group) - counts['changed']
            failures, answered, result = 0, False, 'done'
            while queue:
                if self.state['calls'] >= self.CALLS_PER_RUN:
                    result = 'limit'
                    break
                if failures >= self.MAX_FAILURES or self.chat.settings.get().get('paused'):
                    result = 'failed' if failures >= self.MAX_FAILURES else 'paused'
                    break
                newest, scope_id, group = queue.pop(0)
                kept, blocks, snapshot = await asyncio.to_thread(self.material, group)
                self.state['done'] += len(group) - len(kept)
                if not kept or snapshot is None or not self._allowed(scope_id):
                    self.state['done'] += len(kept)
                    continue
                found, trouble, exc = await self._attempt(kept, blocks, snapshot)
                if trouble == 'budget':
                    result = 'budget'
                    break
                if trouble == 'withdrawn':
                    self.state['done'] += len(kept)
                    continue
                if trouble in ('refused', 'request') and len(kept) > 1:
                    # One of these may be the trouble, so halve them: after the others once the model has answered
                    # something, so that those get through, and at once before that, to see whether it can at all.
                    failures = failures + 1 if trouble == 'request' and not answered else 0
                    half = len(kept) // 2
                    halves = [(newest, scope_id, kept[:half]), (newest, scope_id, kept[half:])]
                    queue = queue + halves if answered else halves + queue
                    continue
                if trouble == 'refused' or trouble == 'request' and answered:
                    found, failures = {kept[0]['id']: ('unsure', 'refused')}, 0     # nor would it be answered next time
                elif trouble:                           # asked about again next time
                    failures += 1
                    self.state['errors'] += 1
                    self.state['done'] += len(kept)
                    self.store.add_exception(self.NAME + '_error', self.TEXTS['item_error'], exc,
                                             scope_id=scope_id, run_id=run_id, records=len(kept))
                    continue
                else:
                    failures, answered = 0, True
                answers = [(item, *found[item['id']]) for item in kept if item['id'] in found]
                self._add(await asyncio.to_thread(self._settle_all, run_id, answers), len(kept))
                reasons.update(reason for _, verdict, reason in answers if verdict != 'yes' and reason)
        except asyncio.CancelledError:
            result = 'stopped'
            raise
        except Exception:
            result = 'failed'
            raise
        finally:
            self.state.update(status=result, finished_at=stamp(utc_now()))
            if self.state['total']:
                details = {key: value for key, value in self.state.items() if key != 'status'}
                self.store.add_event(self.NAME + '_run', self.TEXTS['run'], **details, result=result, reasons=dict(reasons))
        return dict(self.state)

    def begin(self):
        """Start a run in the background, for the page."""
        self._check()
        self._run_task = asyncio.create_task(self._guarded(automatic=False), name=self.NAME)

    def revert(self, run_id):
        """Take a run back: what it approved or turned down waits again, for the owner this time."""
        if self.state.get('status') == 'running' and self.state.get('run_id') == run_id:
            raise ValueError('这一轮还在进行，结束后才能撤销')
        restored = changed = 0
        now = stamp(utc_now())
        with self.store._lock, self.store._conn:
            rows = self.store._conn.execute(f"SELECT data FROM {self.TABLE} WHERE json_extract(data,'$.recheck.run_id')=?", (run_id,)).fetchall()
            if not rows:
                raise ValueError('没有找到这一轮复核')
            for (raw,) in rows:
                record = json.loads(raw)
                mark = record['recheck']
                if mark.get('outcome') not in self.OUTCOMES.values():
                    continue
                if record.get('version') != mark.get('version'):
                    changed += 1            # edited, merged or removed since: not ours to undo
                    continue
                version = record['version'] + 1
                record.update(status='pending', version=version, updated_at=now,
                              recheck={**mark, 'outcome': 'reverted', 'version': version})
                self._write(record)
                restored += 1
        self.store.add_event(self.NAME + '_revert', self.TEXTS['revert'], run_id=run_id, restored=restored, changed=changed)
        return {'run_id': run_id, 'restored': restored, 'changed': changed}

    # Every night

    def due(self, now=None):
        """Whether tonight's run should start: switched on, past HOUR, and no run yet today."""
        config = self.chat.settings.get()
        section = config[self.SECTION]
        if (not section.get('recheck_enabled') or section.get('review_mode', 'automatic') != 'automatic' or config.get('paused')
                or self.state.get('status') == 'running'):
            return False
        now = now or utc_now()
        if now.astimezone(config_zone(config)).hour < self.HOUR:
            return False
        start, _ = day_bounds(config, now=now)
        with self.store._lock:
            row = self.store._conn.execute('SELECT created_at FROM events WHERE kind=? ORDER BY created_at DESC LIMIT 1', (self.NAME + '_run',)).fetchone()
        return not row or row[0] < start

    async def _guarded(self, *, automatic):
        try:
            await self.run(automatic=automatic)
        except asyncio.CancelledError:
            raise
        except Exception as exc:        # never stops the service
            self.store.add_exception(self.NAME + '_error', self.TEXTS['error'], exc)

    async def start(self):
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = asyncio.create_task(self._loop(), name=self.NAME + '-nightly')

    async def _loop(self):
        await asyncio.sleep(self.FIRST_DELAY_SECONDS)
        while True:
            try:
                due = await asyncio.to_thread(self.due)
            except Exception as exc:
                due = False
                self.store.add_exception(self.NAME + '_error', self.TEXTS['error'], exc)
            if due:
                await self._guarded(automatic=True)
            await asyncio.sleep(self.INTERVAL_SECONDS)

    async def close(self):
        for task in (self._loop_task, self._run_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._loop_task = self._run_task = None
