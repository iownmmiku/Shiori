from shiori.consistency import review
from shiori.db import Store


def test_review_respects_scope_user_and_dates(tmp_path):
    store = Store(tmp_path)
    try:
        for prop in ('preferred_name', 'avoid_name', 'reply_style', 'birthday', 'relationship'):
            for value in ('小林', '小柚') if prop != 'avoid_name' else ('小林',):
                store.create_memory(dict(scope_id='web:default', user_id='owner', property=prop, kind='preference',
                                         content=value, status='active'))
        for user, expiry in [('owner', '2020-01-01T00:00:00Z'), ('other', None)]:
            store.create_memory(dict(scope_id='web:default', user_id=user, property='birthday', kind='fact',
                                     content='不应出现', valid_to=expiry, status='active'))
        report = review(store, 'web:default')
        assert {x['label'] for x in report['issues']} == {'称呼', '语气', '生日', '关系'}
        assert '不应出现' not in str(report)
        assert report['count'] == 5
    finally:
        store.close()


def test_private_reply_review_does_not_echo_message_text(tmp_path):
    store = Store(tmp_path)
    try:
        for prop, text in [('avoid_name', '不要称呼我为：阿林'), ('reply_style', '希望回复简短清楚')]:
            store.create_memory(dict(scope_id='web:default', user_id='owner', property=prop, kind='preference',
                                     content=text, status='active'))
        for _ in range(3):
            store.add_message('web:default', 'assistant', 'assistant', '阿林，' + '示例' * 110)
        report = review(store, 'web:default')
        assert {item['label'] for item in report['issues']} == {'称呼', '语气'}
        assert '示例' not in str(report)
    finally:
        store.close()


def test_scheduled_reads_finish_while_chat_holds_store_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from shiori.consistency import _candidates

    store = Store(tmp_path)
    try:
        store.upsert_scope({'id': 'qq:private:102', 'enabled': False})
        store.upsert_scope({'id': 'qq:private:103'})
        for scope in ('web:default', 'qq:private:102'):
            store.create_memory(dict(scope_id=scope, user_id='owner', property='birthday', kind='fact',
                                     content='一月', status='active'))
        with ThreadPoolExecutor(max_workers=1) as worker, store._lock:
            assert worker.submit(_candidates, store).result(timeout=30) == ['web:default']
            result = worker.submit(review, store, 'web:default').result(timeout=30)
            assert result['count'] == 0
    finally:
        store.close()
