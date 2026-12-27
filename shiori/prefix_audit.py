"""Bounded in-process comparison. No prompt text or digests go to the ledger."""
import hashlib
import json
from collections import OrderedDict


class PrefixAudit:
    def __init__(self):
        self.previous = OrderedDict()

    def observe(self, key, payload):
        parts = []
        def add(label, obj):
            raw = json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode()
            parts.append((label, len(raw), hashlib.blake2s(raw, digest_size=16).digest()))

        add('工具', payload.get('tools') or [])
        for index, message in enumerate(payload['messages']):
            role = message.get('role')
            label = {'system': '系统与人格', 'tool': '工具结果', 'assistant': '历史回复',
                     'user': '用户与上下文'}.get(role, '其他')
            if role == 'system' and index:
                text = message.get('content')
                label = '本轮提示' if index == 1 else '其他系统消息'
                if isinstance(text, str):
                    for start, name in (('以下是当前允许使用的参考数据', '记忆与参考资料'),
                                        ('【本轮回复计划', '回复计划'), ('以下为带来源', '历史摘要'),
                                        ('【当前原消息时间】', '消息时间')):
                        if text.startswith(start):
                            label = name
                            break
            add(label, message)
        old = self.previous.pop(key, None)
        self.previous[key] = parts
        if len(self.previous) > 256:
            self.previous.popitem(last=False)
        if old is None:
            return '首次采样'
        for previous, current in zip(old, parts):
            if previous != current:
                return current[0]
        return '仅追加' if len(parts) > len(old) else '截短' if len(parts) < len(old) else '一致'
