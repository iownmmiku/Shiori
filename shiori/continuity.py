"""Conservative, local continuity hints. Only reviewed history supplies topics."""
from datetime import datetime, timezone, timedelta
import re

from .timezones import message_anchor

BOUNDARY = re.compile(r'别再?(?:提|问|聊|发|打扰)|不要(?:再)?(?:问|提|聊|发|打扰)|不想(?:聊|提|说)|别主动|别来烦')
PLAN = re.compile(r'(?:明天|明日|后天).{0,12}?(面试|考试|演出|比赛|答辩|排练|旅行|搬家|发布会|开学)')
DONE = re.compile(r'取消|改期|延期|结束|完了|不去了|通过了|没过|已经|考完|面完|作废')
PROMISE = re.compile(r'(?:回头|晚点|改天|下次|等会儿?).{0,6}(?:再聊|告诉你|给你看|跟你说)')


def follow_up(history, user, current, zone, now=None):
    """A pending topic expires after two days. Don't initiate a new conversation."""
    if BOUNDARY.search(current) or DONE.search(current):
        return None
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(zone)
    candidate = None
    for m in history:
        text = m.get('content') or ''
        meta = m.get('metadata') or {}
        if m.get('role') == 'assistant':
            if candidate and (meta.get('follow_up_source') == candidate['id'] or
                              (candidate['topic'] in text and re.search(r'[?？]|怎么样|如何', text))):
                candidate = None
            continue
        if str(m.get('user_id')) != str(user) or meta.get('forwarded') or meta.get('reply_to_id'):
            continue
        if BOUNDARY.search(text) or DONE.search(text):
            candidate = None
            continue
        if candidate and (candidate['topic'] in text or '不提' in text):
            candidate = None
        at = message_anchor(m)
        if not at or at > now or now - at > timedelta(days=4):
            continue
        match = PLAN.search(text)
        if not match and not PROMISE.search(text):
            continue
        if re.search(r'[?？]|他|她|朋友|同事|同学', text) or (match and '你' in text):
            continue
        topic = match[1] if match else '上次约好继续聊的话题'
        due = at.astimezone(zone).date() + timedelta(days=2 if '后天' in text else 1)
        if due <= local.date() <= due + timedelta(days=1) and topic not in current:
            candidate = dict(id=m['id'], topic=topic)
    return candidate


def schedule_hint(schedule):
    if not schedule:
        return ''
    slot = schedule.get('slot') or {}
    text = ' '.join(str(slot.get(k, '')) for k in ('title', 'activity', 'name', 'summary')) if isinstance(slot, dict) else str(slot)
    for terms, hint in [('睡觉|睡眠|休息', '休息时语气可以轻一些。'),
                        ('考试|备考|答辩', '有些紧张，别把压力转嫁给对方。'),
                        ('排练|演出|练琴', '聊到相关话题时可以流露一点投入和兴奋。')]:
        if re.search(terms, text):
            return hint
    return ''


def opening_reason(lines, interests, schedule):
    """Use only public conversational cues, never private follow-ups."""
    text = ' '.join(item['text'] for item in lines)
    if BOUNDARY.search(text):
        return None
    if re.search(r'大家.{0,12}(?:觉得|想不想|推荐)|聊到哪|接着聊', text):
        return '接续群里尚未结束的公开讨论，不点名追问个人经历'
    if any(word in text for word in re.findall(r'[\w]{2,10}', interests)):
        return '从群里共同感兴趣的内容聊起'
    if schedule_hint(schedule):
        return '可以分享角色日程里的小事，不说私人约定或日程细节'
    return '只在有适合全群的轻松话题时开口，否则跳过'
