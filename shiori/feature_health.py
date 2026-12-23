"""Which features keep failing their model calls, in plain words.

A model call can come back from a healthy service and still be thrown away:
the model spent its whole output allowance thinking and the answer was cut
off, or a content filter stopped it. That is not an outage, so the outage
alerts stay silent while the feature it serves does nothing. On 2026-11-30
image captions failed 172 of 174 calls this way for a day before anyone saw.

The provider reports how every call of a purpose ended. This module keeps
the last calls of each purpose, shows them on the overview page, and calls
``on_failing`` once when most recent calls of a feature failed and
``on_recovered`` once it works again (alerts.py sends both to the QQ
administrators). A cancelled call or a local veto is not a failure.

Counts live in memory and start again after a restart.
"""
from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timezone

from .provider import (ProviderContentFilterError, ProviderOutputBudgetError, ProviderTimeoutError,
                       is_budget_exceeded, service_failure)

WINDOW = 20          # recent calls kept per feature
MIN_CALLS = 10       # a feature is judged only once it made this many recent calls
RECOVERED = 10       # successes in a row that end an alert

LABELS = {
    'chat': '生成回复', 'planner': '回复判断', 'gate': '群聊判断', 'image_caption': '图片描述',
    'memory_extract': '记忆整理', 'memory_recheck': '记忆复核', 'jargon_recheck': '黑话复核', 'jargon_learning': '黑话学习', 'expression_learning': '表达学习',
    'sticker_vision': '表情包识别', 'context_digest': '长对话整理', 'summary': '上下文整理',
    'topic_starter': '主动开话题', 'knowledge': '人格知识', 'schedule': '角色日程', 'schedule_diary': '角色日程',
    'schedule_adaptive': '角色日程', 'distillation': '人格蒸馏', 'persona_trial': '人格试聊',
    'tool_summary': '工具结果整理', 'computer': '电脑任务',
}
IGNORED = {'connection_test'}   # the settings page's own test button reports its result directly

# reason -> (what happened, what to do). Neither ever holds chat text, addresses or keys.
REASONS = {
    'output_budget': ('输出额度不够：模型回答前想得太久，还没写完就被截断',
                      '可以在“机器人配置 → 模型”里编辑这项功能用的模型，把“思考强度”调低（需要模型服务支持），'
                      '或给这项功能换一个不需要长时间思考的模型；仍然不行时，可能需要更新程序调大这项功能的额度。'),
    'content_filter': ('被模型服务的内容审核拦下', '偶尔出现可以不管；一直出现时，可以给这项功能换一个模型。'),
    'timeout': ('模型迟迟没有回答，等待超时', '模型服务可能太慢或排队太久，请检查模型服务，或给这项功能换一个更快的模型。'),
    'service': ('模型服务出错', '请检查模型服务的地址、密钥和余额（“机器人配置 → 模型”）。'),
    'budget': ('达到了设置里的用量上限',
               '请到“开口与接话 → 高级 · 判断频率与开销”或会话设置的“开销与权限”里查看每日上限。'),
    'other': ('其他错误', '具体原因见“运行概览”页的“功能状况”。'),
}


def classify(exc):
    """(reason, detail) for a failed call; detail is a short fixed phrase or the error's own text."""
    if isinstance(exc, ProviderOutputBudgetError):
        return 'output_budget', ''
    if isinstance(exc, ProviderContentFilterError):
        return 'content_filter', ''
    if isinstance(exc, ProviderTimeoutError):
        return 'timeout', ''
    if getattr(exc, 'circuit_open', False):
        return 'service', '模型暂时熔断'
    detail = service_failure(exc)
    if detail:
        return 'service', detail
    if is_budget_exceeded(exc):
        return 'budget', ''
    return 'other', ' '.join(str(exc).split())[:80]


def label(purpose):
    return LABELS.get(purpose, purpose)


class FeatureHealth:
    def __init__(self):
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._features = {}
        self.on_failing = None      # (purpose, label, recent, failed, reason_text, advice) -> sent?
        self.on_recovered = None    # (purpose, label) -> sent?

    def _feature(self, purpose):
        return self._features.setdefault(purpose, {
            'recent': deque(maxlen=WINDOW), 'calls': 0, 'failed': 0, 'reasons': Counter(),
            'last_failure_at': '', 'last_detail': '', 'alerted': False})

    def record(self, purpose, exc=None):
        """One finished model call of a purpose: None for a success, else the error it ended with."""
        purpose = str(purpose or 'chat')
        if purpose in IGNORED:
            return
        item = self._feature(purpose)
        item['calls'] += 1
        if exc is None:
            item['recent'].append('')
        else:
            reason, detail = classify(exc)
            item['recent'].append(reason)
            item['failed'] += 1
            item['reasons'][reason] += 1
            item['last_failure_at'] = datetime.now(timezone.utc).isoformat()
            item['last_detail'] = detail
        self._judge(purpose, item)

    def _judge(self, purpose, item):
        recent = list(item['recent'])
        failed = sum(bool(x) for x in recent)
        if not item['alerted']:
            if len(recent) >= MIN_CALLS and failed * 2 > len(recent) and callable(self.on_failing):
                text, advice = self._reason(item)
                try:
                    item['alerted'] = bool(self.on_failing(purpose, label(purpose), len(recent), failed, text, advice))
                except Exception:
                    pass   # Telling someone can never change how a call ended.
        elif len(recent) >= RECOVERED and not any(recent[-RECOVERED:]):
            item['alerted'] = False
            if callable(self.on_recovered):
                try:
                    self.on_recovered(purpose, label(purpose))
                except Exception:
                    pass

    @staticmethod
    def _reason(item, *, with_detail=False):
        counts = Counter(x for x in item['recent'] if x) or item['reasons']
        if not counts:
            return '', ''
        reason = counts.most_common(1)[0][0]
        text, advice = REASONS[reason]
        detail = item['last_detail'] if reason == 'service' or (with_detail and reason == 'other') else ''
        return (f'{text}（{detail}）' if detail else text), advice

    def snapshot(self):
        items = []
        for purpose, item in self._features.items():
            recent = list(item['recent'])
            failed = sum(bool(x) for x in recent)
            status = 'failing' if len(recent) >= MIN_CALLS and failed * 2 > len(recent) else 'some' if failed else 'ok'
            text, advice = self._reason(item, with_detail=True) if item['failed'] else ('', '')
            items.append({'purpose': purpose, 'label': label(purpose), 'status': status, 'recent': len(recent),
                          'recent_failed': failed, 'calls': item['calls'], 'failed': item['failed'],
                          'reason_text': text, 'advice': advice, 'last_failure_at': item['last_failure_at']})
        rank = {'failing': 0, 'some': 1, 'ok': 2}
        items.sort(key=lambda x: (rank[x['status']], -x['calls']))
        return {'started_at': self.started_at, 'window': WINDOW, 'items': items}

    def checks(self):
        """Diagnostics entries for the features most of whose recent calls failed."""
        return [{'id': 'feature_' + x['purpose'], 'label': f'{x["label"]}最近多数没成功', 'status': 'warning',
                 'message': f'最近 {x["recent"]} 次模型调用有 {x["recent_failed"]} 次没有成功：{x["reason_text"]}。{x["advice"]}'}
                for x in self.snapshot()['items'] if x['status'] == 'failing']
