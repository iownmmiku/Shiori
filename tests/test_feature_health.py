"""Feature health (feature_health.py): a feature whose model calls keep coming back unusable is shown on the
overview page and reported to the QQ administrators once, and again when it works; a healthy service that cuts
off every caption must not stay invisible the way it did on 2026-11-30."""
import asyncio
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from shiori import alerts as al
from shiori import feature_health as fh
from shiori.api import create_app
from shiori.db import Store
from shiori.provider import (Provider, ProviderBudgetExceededError, ProviderConnectionError, ProviderContentFilterError,
                             ProviderError, ProviderOutputBudgetError, ProviderTimeoutError)
from shiori.settings import DEFAULTS, Settings as SettingsStore


@pytest.fixture
def anyio_backend():
    return 'asyncio'


class Settings:
    def __init__(self, enabled=True):
        self.config = deepcopy(DEFAULTS)
        self.config['alerts'] = dict(al.DEFAULTS, enabled=enabled)
        self.config['access']['administrators'] = [{'platform': 'onebot', 'account_id': '10001', 'instance_id': '', 'label': '管理员'}]

    def get(self):
        return deepcopy(self.config)


class Outbox:
    def __init__(self):
        self.sent = []

    async def __call__(self, scope_id, text):
        self.sent.append((scope_id, text))
        return True


def cut_off():
    return ProviderOutputBudgetError('模型输出额度已用完，思考未结束或正文被截断；请增加输出额度或选择适合此任务的模型')


def test_each_failure_is_named_in_plain_words():
    assert fh.classify(cut_off())[0] == 'output_budget'
    assert fh.classify(ProviderContentFilterError())[0] == 'content_filter'
    assert fh.classify(ProviderTimeoutError('超时'))[0] == 'timeout'
    assert fh.classify(ProviderConnectionError('无法连接模型服务')) == ('service', '连接失败')
    assert fh.classify(ProviderBudgetExceededError('今日预算已用完'))[0] == 'budget'
    assert fh.classify(ProviderError('当前任务模型未启用视觉输入，请在模型池确认能力')) == (
        'other', '当前任务模型未启用视觉输入，请在模型池确认能力')
    assert set(fh.REASONS) == {'output_budget', 'content_filter', 'timeout', 'service', 'budget', 'other'}
    assert fh.label('image_caption') == '图片描述' and fh.label('something_new') == 'something_new'


def test_most_recent_calls_failing_is_reported_once_and_recovery_once():
    health, failing, recovered = fh.FeatureHealth(), [], []
    health.on_failing = lambda *args: failing.append(args) or True
    health.on_recovered = lambda *args: recovered.append(args) or True
    for _ in range(9):
        health.record('image_caption', cut_off())
    assert not failing                                   # fewer than ten calls: not judged yet
    health.record('image_caption', cut_off())
    assert len(failing) == 1
    purpose, name, recent, failed, reason, advice = failing[0]
    assert (purpose, name, recent, failed) == ('image_caption', '图片描述', 10, 10)
    assert reason.startswith('输出额度不够') and '思考强度' in advice
    for _ in range(5):
        health.record('image_caption', cut_off())
    assert len(failing) == 1                             # one alert, not one per failure
    for _ in range(9):
        health.record('image_caption')
    assert not recovered
    health.record('image_caption')
    assert recovered == [('image_caption', '图片描述')]
    item = health.snapshot()['items'][0]
    assert (item['calls'], item['failed'], item['recent'], item['recent_failed']) == (25, 15, 20, 10)


def test_a_feature_that_fails_now_and_then_is_shown_but_not_reported():
    health, failing = fh.FeatureHealth(), []
    health.on_failing = lambda *args: failing.append(args) or True
    for n in range(20):
        health.record('planner', cut_off() if n % 4 == 0 else None)
    health.record('memory_extract', ProviderTimeoutError('超时'))
    health.record('chat')
    assert not failing and health.checks() == []
    items = {x['purpose']: x for x in health.snapshot()['items']}
    assert items['planner']['status'] == 'some' and items['planner']['recent_failed'] == 5
    assert items['memory_extract']['status'] == 'some' and items['memory_extract']['reason_text'].startswith('模型迟迟没有回答')
    assert items['chat']['status'] == 'ok' and items['chat']['reason_text'] == ''


def test_with_alerts_off_nothing_is_marked_sent_so_no_lone_recovery_follows():
    health, recovered, calls = fh.FeatureHealth(), [], []
    health.on_failing = lambda *args: calls.append(args) or False      # alerts off: nothing went out
    health.on_recovered = lambda *args: recovered.append(args) or True
    for _ in range(12):
        health.record('jargon_learning', cut_off())
    assert len(calls) == 3                               # tried at 10, 11, 12; never marked as sent
    for _ in range(20):
        health.record('jargon_learning')
    assert not recovered


def test_a_check_names_the_failing_feature_and_what_to_do():
    health = fh.FeatureHealth()
    for _ in range(12):
        health.record('image_caption', cut_off())
    [check] = health.checks()
    assert check['id'] == 'feature_image_caption' and check['status'] == 'warning'
    assert check['label'] == '图片描述最近多数没成功' and '最近 12 次模型调用有 12 次没有成功' in check['message']
    assert '机器人配置 → 模型' in check['message']
    assert health.snapshot()['items'][0]['status'] == 'failing'


@pytest.mark.anyio
async def test_the_alert_text_is_fixed_and_spaced_out(tmp_path):
    store, outbox = Store(tmp_path), Outbox()
    alerts = al.Alerts(Settings(), store, outbox)
    assert alerts.feature_failing('image_caption', '图片描述', 20, 19, fh.REASONS['output_budget'][0], fh.REASONS['output_budget'][1])
    assert not alerts.feature_failing('image_caption', '图片描述', 20, 20, 'x', 'y')     # within 30 minutes
    assert alerts.feature_recovered('image_caption', '图片描述')
    await asyncio.gather(*list(alerts._jobs))
    texts = [text for _, text in outbox.sent]
    assert len(texts) == 2 and all(text.startswith(al.PREFIX) for text in texts)
    assert '“图片描述”最近 20 次模型调用有 19 次没有成功' in texts[0] and '输出额度不够' in texts[0]
    assert '“图片描述”已恢复' in texts[1]
    kinds = [item['details']['alert'] for item in store.list_events(20) if item['kind'] == 'alert']
    assert sorted(kinds) == ['feature_failing', 'feature_recovered']
    off = al.Alerts(Settings(enabled=False), store, outbox)
    assert not off.feature_failing('planner', '回复判断', 20, 20, 'x', 'y')
    store.close()


@pytest.mark.anyio
async def test_the_provider_reports_every_call_but_not_cancellations_or_its_own_vetoes(tmp_path, monkeypatch):
    settings, store = SettingsStore(tmp_path), Store(tmp_path)
    settings.update({'model': {'base_url': 'https://model.test/v1', 'model': 'mock'}})
    provider, seen = Provider(settings, store), []
    provider.on_call_result = lambda purpose, exc: seen.append((purpose, type(exc).__name__ if exc else None))

    async def budget(*args, **kwargs):
        raise cut_off()

    async def fine(*args, **kwargs):
        return {'content': '一只猫'}

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(provider, '_complete', budget)
    with pytest.raises(ProviderOutputBudgetError):
        await provider.complete([{'role': 'user', 'content': '图'}], purpose='image_caption')
    monkeypatch.setattr(provider, '_complete', fine)
    await provider.complete([{'role': 'user', 'content': '图'}], purpose='image_caption')
    # An explicit config (the caption path passes one) is reported too.
    await provider.complete([{'role': 'user', 'content': '图'}], purpose='image_caption',
                            config={'id': 'x', 'base_url': 'https://model.test/v1', 'model': 'mock'})
    with pytest.raises(ProviderError):
        await provider.complete([{'role': 'user', 'content': '在吗'}], purpose='planner', before_send=lambda: False)
    monkeypatch.setattr(provider, '_complete', cancelled)
    with pytest.raises(asyncio.CancelledError):
        await provider.complete([{'role': 'user', 'content': '在吗'}], purpose='planner')
    assert seen == [('image_caption', 'ProviderOutputBudgetError'), ('image_caption', None), ('image_caption', None)]
    store.close()


def test_the_app_wires_it_and_the_overview_shows_it(tmp_path):
    app = create_app(tmp_path, start_workers=False)
    health, alerts = app.state.feature_health, app.state.alerts
    assert app.state.provider.on_call_result == health.record
    assert health.on_failing == alerts.feature_failing and health.on_recovered == alerts.feature_recovered
    for _ in range(12):
        app.state.provider._note_call('image_caption', cut_off())
    app.state.provider._note_call('planner', None)
    app.state.provider._note_call('connection_test', cut_off())      # the settings page's own test
    with TestClient(app, headers={'Authorization': 'Bearer ' + app.state.settings.token}) as client:
        body = client.get('/api/diagnostics').json()
    assert [x['purpose'] for x in body['features']['items']] == ['image_caption', 'planner']
    assert body['features']['items'][0]['status'] == 'failing'
    assert any(check['id'] == 'feature_image_caption' and check['status'] == 'warning' for check in body['checks'])
    app.state.store.close()
