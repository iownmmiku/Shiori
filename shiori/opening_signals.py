"""Per-conversation signals only. No transcript is copied into analytics."""
from collections import Counter
from datetime import datetime, timedelta, timezone
import re
from difflib import SequenceMatcher

from .continuity import follow_up


STOP = re.compile(r'(?:别|不要|不想|不用|停止|禁止)(?:再|来|你|主动|给我|跟我|和我)*(?:打扰|主动|找我|发消息|联系|来烦|开话题|聊天了)|免打扰|别来烦')
RESUME = re.compile(r'可以(?:再)?主动|恢复主动|可以找我|解除免打扰')
LOCAL = re.compile(r'(别|不要|不想|不用)(再)?(问|提|说|聊|发)')
TOPICS = ('考试','面试','答辩','排练','音乐','旅行','星空','流星','游戏','电影','摄影','咖啡','甜点','便利店','巧克力','贝斯','可丽饼','演出','比赛','工作','学习','天气')


def stamp(m):
    return datetime.fromisoformat(m['created_at'].replace('Z', '+00:00')).astimezone(timezone.utc)


def opened(m):
    return m['role'] == 'assistant' and (m.get('metadata') or {}).get('topic_starter')


def topic(text):
    return next((w for w in TOPICS if w in text), '日常')


def similar(text, previous):
    clean = lambda x: re.sub(r'[\W_]+', '', x.casefold())
    for old in previous:
        if (topic(text) != '日常' and topic(old) == topic(text)) or SequenceMatcher(None, clean(text), clean(old)).ratio() >= .68:
            return True
    return False


def boundary(records, now, private):
    for m in reversed(records):
        if m['role'] != 'user' or (m.get('metadata') or {}).get('forwarded'):
            continue
        text = m.get('content','')
        if STOP.search(text) or re.fullmatch(r'(?:别|不要|不想)再?(?:问|聊|说)了?[。！! ]*',text):
            if private or now-stamp(m) < timedelta(hours=24):
                return True
        if private and RESUME.search(text):
            break
    return False


def activity(records, zone, now):
    # Require several distinct days, so a single burst never changes frequency.
    active = [stamp(m).astimezone(zone) for m in records if m['role']=='user' and now-stamp(m)<timedelta(days=30)]
    hours = Counter((t.date(),t.hour//3) for t in active)
    peaks = Counter(block for day,block in hours)
    peak = peaks.most_common(1)
    preferred = peak[0][0] if peak and peak[0][1]>=3 else None
    return preferred, len({t.date() for t in active})


def stats(records, now):
    starts = [i for i,m in enumerate(records) if opened(m) and now-stamp(m)<timedelta(days=30)]
    replies = turns = samples = 0
    for i in starts:
        first = stamp(records[i])
        count = 0
        for m in records[i+1:]:
            if opened(m) or stamp(m)-first > timedelta(hours=2):
                break
            count += m['role']=='user'
        if count or now-first >= timedelta(hours=2):
            samples += 1
            replies += int(count>0)
            turns += count
    return dict(starts=len(starts), samples=samples, replies=replies, turns=turns)


def motive(records, private, now, zone, slot, preference, interests, prior):
    users = [m for m in records if m['role']=='user' and not (m.get('metadata') or {}).get('forwarded')]
    text = ' '.join(m.get('content','') for m in users[-4:])
    if private and users:
        due = follow_up(records, users[-1]['user_id'], '', zone, now)
        if due:
            return '跟进', '可以轻轻问起'+due['topic']+'，不推断结果', due['id']
        if re.search(r'压力|难过|不舒服|好累|烦恼|焦虑|紧张',text) and not re.search(r'好多了|没事了|解决了',text):
            return '关心','轻声关心近况，不复述敏感细节，不作诊断',None
    if re.search(r'下次|改天|有没有|觉得|接着聊|聊到哪|还没聊完',text):
        return '延续','接续未完的公开讨论' if not private else '接续还没聊完的话题',None
    if preference or any(w in interests and w in text for w in TOPICS):
        return '好奇','从共同兴趣展开一个轻松的问题',None
    if slot:
        return '分享','根据当前角色日程分享一点感受，不能把计划说成已经发生的经历',None
    if private and users and now-stamp(users[-1])>timedelta(hours=24) and prior['replies']:
        return '想念','自然打个招呼，不提等待时间，不施压',None
    return '分享','分享角色的兴趣或此刻的想法，不虚构经历',None
