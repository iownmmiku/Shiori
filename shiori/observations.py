"""Read-only comparisons and local alerts. No prompts leave the database."""
import asyncio
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from .consistency import _reader


def _stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def spending(store, settings, now):
    """Compare the last hour with the preceding 24 complete rolling hours."""
    end = now - timedelta(hours=1)
    with _reader(store) as db:
        rows = db.execute("""SELECT CAST((julianday(?) - julianday(created_at))*24 AS INTEGER),
                                SUM(input_tokens + output_tokens),count(*)
                           FROM usage WHERE created_at>=? AND created_at<? GROUP BY 1""",
                          (_stamp(now), _stamp(end - timedelta(hours=24)), _stamp(now))).fetchall()
    buckets = {k: (tokens, n) for k, tokens, n in rows}
    reference = [buckets[k][0] for k in range(1, 25) if k in buckets]
    current, calls = buckets.get(0, (0, 0))
    baseline = round(median(reference)) if len(reference) >= 6 else None
    factor = settings.get().get('tuning', {}).get('spike_factor', 3)
    spike = baseline is not None and current >= max(50000, baseline * factor) and calls >= 5
    return dict(tokens=current, calls=calls, baseline=baseline, factor=factor, spike=spike)


def _percentile(values, fraction):
    return round(sorted(values)[math.ceil(len(values)*fraction)-1]) if values else None


def comparisons(store, params):
    with _reader(store) as db:
        calls = db.execute("""SELECT json_extract(data,'$.provider_id'), json_extract(data,'$.model'),
                                  json_extract(data,'$.ttft_ms'),json_extract(data,'$.latency_ms'),
                                  json_extract(data,'$.unconfirmed'),input_tokens,output_tokens,
                                  json_extract(data,'$.simple_turn')
                           FROM usage WHERE created_at>=? AND created_at<? AND json_extract(data,'$.purpose')='chat'
                           ORDER BY created_at DESC LIMIT 2000""", params).fetchall()
        replies = db.execute("""SELECT scope_id, json_extract(data,'$.metadata.generation.provider'),
                                json_extract(data,'$.metadata.generation.model'),json_extract(data,'$.content'),
                                json_extract(data,'$.metadata.cut_short'),json_extract(data,'$.metadata.follow_up_source')
                              FROM messages WHERE created_at>=? AND created_at<? AND role='assistant'
                               AND json_extract(data,'$.metadata.generation.model') IS NOT NULL
                              ORDER BY created_at DESC,rowid DESC LIMIT 2000""", params).fetchall()
        batches = db.execute("""SELECT count(*),coalesce(sum(json_extract(data,'$.details.terms')),0)
                                FROM events WHERE kind='jargon_batch' AND created_at>=? AND created_at<?""", params).fetchone()
        learning = db.execute("""SELECT count(*),coalesce(sum(json_extract(data,'$.details.inserted')),0),
                                 coalesce(sum(json_extract(data,'$.details.deduplicated')),0)
                                 FROM events WHERE kind='memory_extract_result' AND created_at>=? AND created_at<?""",params).fetchone()
        skipped = db.execute("SELECT count(*) FROM events WHERE kind='memory_local_skip' AND created_at>=? AND created_at<?",params).fetchone()[0]
    grouped = defaultdict(list)
    for provider, model, *row in calls:
        grouped[provider or 'default', model].append(row)
    quality = defaultdict(lambda: dict(samples=0, repeated=0, cut=0, reminders=0, artifacts=0))
    previous = {}
    for scope, provider, model, text, cut, follow in replies:
        record = quality[provider or 'default', model]
        line = (text or '').strip()
        record['samples'] += 1
        record['cut'] += bool(cut)
        record['reminders'] += bool(follow)
        record['repeated'] += len(line) >= 10 and previous.get(scope) == line
        record['artifacts'] += bool(re.search(r'<think>|<tool_call>|作为(?:一名|一个)?(?:AI|人工智能)', line, re.I))
        previous[scope] = line
    models = []
    for (provider, model), entries in grouped.items():
        first = [x[0] for x in entries if not x[2] and type(x[0]) in (float,int)]
        models.append(dict(provider=provider, model=model, calls=len(entries), reported=len(first),
                           first_ms=_percentile(first, .5), slow_ms=_percentile(first,.95),
                           simple=sum(bool(x[5]) for x in entries), uncertain=sum(bool(x[2]) for x in entries),
                           tokens=sum(x[3]+x[4] for x in entries), **quality[provider, model]))
    return dict(models=models, batches=batches[0], terms=batches[1], memory_calls=learning[0],
                inserted=learning[1], reused=learning[2], skipped=skipped)


async def watch_spending(store, settings):
    while True:
        await asyncio.sleep(300)
        try:
            if settings.get().get('paused'):
                continue
            now = datetime.now(timezone.utc)
            result = await asyncio.to_thread(spending, store, settings, now)
            if result['spike']:
                last = await asyncio.to_thread(store.last_event, 'usage_spike')
                if not last or last['created_at'] < _stamp(now-timedelta(hours=1)):
                    await asyncio.to_thread(store.add_event, 'usage_spike', '最近一小时模型用量异常升高，请检查统计页', **result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await asyncio.to_thread(store.add_exception, 'usage_monitor_error', '用量检查未完成', exc)


def diagnostics(store, params):
    """Summarize time-bounded ledger and event rows without exception or chat bodies."""
    with _reader(store) as db:
        reasons = db.execute("""
            SELECT json_extract(data,'$.termination_reason'),json_extract(data,'$.purpose'),
                   json_extract(data,'$.model'),COUNT(*),MAX(created_at)
            FROM usage WHERE created_at>=? AND created_at<? AND json_extract(data,'$.unconfirmed')=1
            GROUP BY 1,2,3 ORDER BY 5 DESC""", params).fetchall()
        events = db.execute("""
            SELECT kind,COUNT(*),MAX(created_at),
                   MAX(CASE WHEN kind='loop_stall' THEN json_extract(data,'$.details.seconds') END)
            FROM events WHERE created_at>=? AND created_at<? AND
             (kind IN ('loop_stall','model','usage_spike','topic_starter_recovered','model_content_filter',
                       'model_output_budget') OR kind GLOB '*_error' OR kind GLOB '*_failed')
            GROUP BY kind ORDER BY 3 DESC""", params).fetchall()
        delays = db.execute("""
            SELECT json_extract(data,'$.details.retry_minutes'),COUNT(*) FROM events
            WHERE created_at>=? AND created_at<? AND kind='topic_starter_error'
              AND json_type(data,'$.details.retry_minutes')='integer' GROUP BY 1""", params).fetchall()
    counts = dict(failures=0, cancelled=0, unknown=0)
    rows = []
    for reason, purpose, model, count, last in reasons:
        bucket = ('cancelled' if reason == 'cancelled' else
                  'unknown' if not reason or reason == 'unknown' else 'failures')
        counts[bucket] += count
        rows.append(dict(reason=reason or 'unknown', purpose=purpose, model=model,
                         count=count, last=last, category=bucket))
    return dict(**counts, requests=rows,
                events=[dict(kind=k, count=n, last=t, longest=seconds) for k,n,t,seconds in events],
                retries=sum(n for _,n in delays))
