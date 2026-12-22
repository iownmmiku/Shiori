"""A daily minimum (每天至少说几次): while she has said less in a group than
the day's share of its target, joining in needs a lower score. Local fakes only."""
import json
from copy import deepcopy
from datetime import datetime

import pytest

from shiori import social as social_module
from shiori.db import Store
from shiori.settings import DEFAULTS
from shiori.social import DAILY_MIN_FLOOR, REFRACTORY_HALF_LIFE, SocialEngine, paced_share
from shiori.timezones import config_zone

GROUP = 'qq:group:202'


@pytest.fixture
def anyio_backend():
    return 'asyncio'


class Settings:
    def __init__(self):
        self.config = deepcopy(DEFAULTS)
        self.config['model'].update(base_url='https://test.invalid/v1', model='mock')
        self.config['onebot'].update(enabled=True, chat_policy='blacklist')
        self.config['planner'].update(min_interval_ms=0, eagerness=25)

    def get(self):
        return deepcopy(self.config)


class Planner:
    def __init__(self):
        self.value = 45

    async def complete(self, messages, **kwargs):
        payload = json.loads(messages[-1]['content'])
        return {'content': json.dumps({'action': 'reply', 'target_message_id': payload['current_message_id'],
                                       'target_user_id': payload['current_user_id'], 'addressed_to_bot': False,
                                       'intent': '接一句', 'reason': '理由', 'needed_info': [], 'value': self.value})}


def at(hour, minute=0):
    return datetime(2026, 11, 30, hour, minute)


def test_the_day_is_paced_from_eight_to_midnight_less_quiet_hours():
    assert paced_share({}, at(7, 59)) == 0 and paced_share({}, at(8)) == 0
    assert paced_share({}, at(16)) == 0.5 and paced_share({}, at(23, 59)) == 959 / 960
    quiet = {'quiet_start': '22:00', 'quiet_end': '09:00'}            # 09:00-22:00 left
    assert paced_share(quiet, at(9)) == 0 and paced_share(quiet, at(15, 30)) == 0.5 and paced_share(quiet, at(23)) == 1
    assert paced_share({'quiet_start': '12:00', 'quiet_end': '14:00'}, at(13)) == 240 / 840
    assert paced_share({'settings': {'quiet_start': '08:00', 'quiet_end': '23:59'}}, at(12)) == 0
    assert paced_share({'quiet_start': '08:00', 'quiet_end': '00:00'}, at(12)) is None    # no speaking time left
    assert paced_share({'quiet_start': 'bad', 'quiet_end': '09:00'}, at(16)) == 0.5


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store, settings, planner = Store(tmp_path), Settings(), Planner()
    store.upsert_scope({'id': GROUP, 'cooldown_seconds': 0, 'merge_window_ms': 0, 'daily_min_replies': 10})
    clock = {'hour': 16}
    monkeypatch.setattr(social_module, 'local_now', lambda settings=None: datetime.now(config_zone(settings)).replace(
        hour=clock['hour'], minute=0, second=0, microsecond=0))
    social = SocialEngine(store, settings, planner)
    yield store, settings, planner, social, clock
    store.close()


def options(settings):
    return {**settings.get()['planner']}


def test_progress_counts_her_messages_in_the_group_today(setup):
    store, _, _, social, clock = setup
    for _ in range(3):
        store.add_message(GROUP, 'assistant', 'assistant', '我说的')
    store.add_message(GROUP, '303', 'user', '别人说的')
    store.add_message('qq:group:999', 'assistant', 'assistant', '另一个群')
    assert social.daily_progress(store.get_scope(GROUP)) == {'target': 10, 'due': 5, 'said': 3}
    store.add_message(GROUP, 'assistant', 'assistant', '又说一句')
    assert social.daily_progress(store.get_scope(GROUP))['said'] == 3      # counted a moment ago
    social.note_reply(GROUP, '303')
    assert social.daily_progress(store.get_scope(GROUP))['said'] == 4      # a reply counts again
    clock['hour'] = 7
    assert social.daily_progress(store.get_scope(GROUP))['due'] == 0
    store.upsert_scope({'id': GROUP, 'daily_min_replies': 0})
    assert social.daily_progress(store.get_scope(GROUP)) is None


def test_the_threshold_falls_only_while_she_is_behind(setup):
    _, settings, _, social, _ = setup
    assert social.reply_threshold(GROUP, options(settings)) == 82.5
    assert social.reply_threshold(GROUP, options(settings), {'target': 10, 'due': 5, 'said': 5}) == 82.5
    behind = {'target': 10, 'due': 5, 'said': 2}
    assert social.reply_threshold(GROUP, options(settings), behind) == DAILY_MIN_FLOOR
    social.note_reply(GROUP, '303', proactive=True)                         # catching up is spaced out
    assert social.reply_threshold(GROUP, options(settings), behind) == DAILY_MIN_FLOOR + 20
    social._proactive_replies[GROUP][0] -= REFRACTORY_HALF_LIFE
    assert social.reply_threshold(GROUP, options(settings), behind) == DAILY_MIN_FLOOR + 10
    settings.config['planner']['eagerness'] = 100                           # the floor is below even the lowest usual base (45)
    assert social.reply_threshold(GROUP, options(settings)) == 45 + 10
    assert social.reply_threshold(GROUP, options(settings), behind) == DAILY_MIN_FLOOR + 10


@pytest.mark.anyio
async def test_a_group_behind_its_minimum_joins_in_at_a_middling_score(setup):
    store, settings, planner, social, clock = setup
    settings.config['planner']['skip_out_of_reach'] = False   # what the Planner itself decides; by default a stranger's line never reaches it at 82.5
    say = lambda: store.add_message(GROUP, '303', 'user', '今天有人去看展吗')
    result = await social.plan(store.get_scope(GROUP), say())
    assert result['reply']
    gate = next(e for e in store.list_events(limit=20) if e['kind'] == 'planner_timing')['details']['gate']
    assert gate['threshold'] == DAILY_MIN_FLOOR and gate['daily_min'] == {'target': 10, 'due': 5, 'said': 0}
    planner.value = 39
    assert not (await social.plan(store.get_scope(GROUP), say()))['reply']
    planner.value = 45
    clock['hour'] = 7                                                       # nothing due before eight
    result = await social.plan(store.get_scope(GROUP), say())
    assert not result['reply'] and result['threshold'] == 82.5
    store.upsert_scope({'id': GROUP, 'daily_min_replies': 0})
    clock['hour'] = 16
    result = await social.plan(store.get_scope(GROUP), say())
    assert not result['reply'] and result['threshold'] == 82.5
    events = [e for e in store.list_events(limit=50) if e['kind'] == 'planner_timing']
    assert 'daily_min' not in events[0]['details']['gate']


def test_the_setting_is_checked(setup):
    store = setup[0]
    for good in (0, 1, 50):
        assert store.upsert_scope({'id': GROUP, 'daily_min_replies': good})['daily_min_replies'] == good
    for bad in (-1, 51, '5', True, 2.5, None):
        with pytest.raises(ValueError, match='每天至少说几次'):
            store.upsert_scope({'id': GROUP, 'daily_min_replies': bad})
    assert store.upsert_scope({'id': 'qq:group:303'})['daily_min_replies'] == 0


def test_the_settings_page_saves_it_through_the_api(tmp_path):
    from fastapi.testclient import TestClient
    from shiori.api import create_app
    from auth_helpers import password_login
    app = create_app(tmp_path / 'api', start_workers=False)
    with TestClient(app) as client:
        password_login(client, app)
        saved = client.put('/api/scopes/' + GROUP, json={'daily_min_replies': 10})
        assert saved.status_code == 200, saved.text
        assert saved.json()['daily_min_replies'] == 10
        for bad in (51, -1, '10', True):
            assert client.put('/api/scopes/' + GROUP, json={'daily_min_replies': bad}).status_code == 400
        assert client.put('/api/scopes/' + GROUP, json={'daily_min_replies': 0}).json()['daily_min_replies'] == 0
