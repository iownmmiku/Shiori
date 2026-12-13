"""Small, shared policies for recall, independent of chat and persistence."""
import math
import re


def shared_scopes(store, space):
    if not space:
        return {}
    return {item['id']: item for item in store.list_scopes()
            if item.get('memory_space') == space and item.get('enabled', True)}


def origins_for(store, scope_id, space):
    return list(dict.fromkeys([scope_id, *shared_scopes(store, space)]))


def warm_wait(batch, now):
    """A single debounce timer coalesces input. A sealed batch goes directly to recall."""
    return batch['last_at'] + .4 - now


def recall_budget_seconds(memory_cfg, text, needed_info=None):
    """Short routine lookups, with the configured full allowance for recall."""
    def seconds(value, fallback):
        return float(value) if (type(value) in (int, float) and 0 < value <= 120
                                and math.isfinite(value)) else fallback

    full = seconds(memory_cfg.get('semantic_timeout_seconds', 8), 8)
    foreground = seconds(memory_cfg.get('foreground_semantic_timeout_seconds', 3), 3)
    queries = [text] if isinstance(text, str) else []
    if isinstance(needed_info, str):
        queries.append(needed_info)
    elif isinstance(needed_info, list):
        queries.extend(item for item in needed_info[:3] if isinstance(item, str))
    recall_intent = re.compile(
        r'记得|回忆|记忆|记住|之前|以前|上次|上回|曾经|旧事|往事|那天|当时|'
        r'昨天|昨晚|前天|前晚|昨夜|前夜|上周|上星期|上个月|去年|生日|'
        r'我的名字|我叫什么|我叫|名字是什么|偏好|喜欢什么|住在哪|'
        r'20\d{2}[-/年]\d{1,2}|'
        r'\b(?:remember|recall|yesterday|last (?:night|week|month|time)|previous(?:ly)?|birthday|my name)\b', re.I)
    if any(recall_intent.search(query[:12000]) for query in queries):
        return full
    return min(full, foreground)

