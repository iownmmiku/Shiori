"""Public search skips channels whose results ignore the query."""
import asyncio
from urllib.parse import quote

from shiori import tools
from shiori.search import SearchService


def _ddg(url):
    return '//duckduckgo.com/l/?uddg=' + quote(url, safe='') + '&amp;rut=abc'


def test_duckduckgo_lite_result_links_keep_their_titles():
    parser = tools._TextParser()
    parser.feed('<a href="/lite/">首页</a><table><tr><td>1.</td><td>'
                f"<a rel=\"nofollow\" href=\"{_ddg('https://zh.wikipedia.org/wiki/关东煮')}\" class='result-link'>关东煮 - <b>维基百科</b></a>"
                "</td></tr><tr><td class='result-snippet'>关东煮是一种日本料理。</td></tr></table>"
                '<h2><a href="https://example.org/page">  另一个\n 结果 </a></h2><a href="https://example.org/nav">导航</a>')
    assert len(parser.search_links) == 2
    assert tools._search_result_url('https:' + parser.search_links[0].replace('&amp;', '&')) == 'https://zh.wikipedia.org/wiki/关东煮'
    assert parser.search_titles[0] == '关东煮 - 维基百科'
    assert ' '.join(parser.search_titles[1].split()) == '另一个 结果'


def _page(url, titles, prefix):
    return {'url': url, 'text': '搜索结果页正文。' * 30,
            'search_links': [f'https://{prefix}{index}.example/page' for index in range(len(titles))],
            'search_titles': titles}


def test_off_topic_results_fall_through_to_the_next_channel(monkeypatch):
    calls = []

    async def read(url):
        calls.append(url)
        if 'bing.com' in url and 'format=rss' not in url:
            return _page(url, ['豆包 - 字节跳动旗下 AI 智能助手', '豆包 - 网页版入口', '豆包 - AI 助手', 'Yahoo Mail'], 'bing')
        if 'lite.duckduckgo.com' in url:
            assert 'kl=cn-zh' in url
            return _page(url, ['关东煮 - 维基百科', '一口暖到心尖！关东煮做法', '文京区 - 维基百科'], 'ddg')
        raise AssertionError('no further channel is needed')

    monkeypatch.setattr(tools, 'read_public', read)
    result = asyncio.run(tools.search_public('关东煮 最新'))
    assert result['channel'] == 'duckduckgo_lite'
    assert result['links'][0] == 'https://ddg0.example/page'
    assert result['failures'] == [{'channel': 'bing_html', 'status': 'off_topic'}]
    assert len(calls) == 2


def test_filler_words_alone_do_not_make_results_on_topic():
    titles = ['最新手机推荐', '2026 最新电影推荐', '什么是 AI']
    assert tools._title_hits('关东煮 最新', titles) == 0
    assert tools._title_hits('关东煮 是什么', ['关东煮是什么', '关东煮的做法']) == 2


def test_when_every_channel_is_off_topic_the_closest_answer_is_returned(monkeypatch):
    async def read(url):
        if 'lite.duckduckgo.com' in url:
            return _page(url, ['关东煮的做法', '雪茄达摩鲨', 'Yahoo Mail'], 'ddg')
        if 'format=rss' in url:
            raise ValueError('网页返回 HTTP 503')
        return _page(url, ['雪茄达摩鲨', 'Yahoo Mail', '豆包'], 'other')

    monkeypatch.setattr(tools, 'read_public', read)
    result = asyncio.run(tools.search_public('关东煮'))
    assert result['channel'] == 'duckduckgo_lite'
    assert result['failures'] == [{'channel': 'bing_html', 'status': 'off_topic'},
                                  {'channel': 'bing_rss', 'status': 'unavailable'},
                                  {'channel': 'duckduckgo_html', 'status': 'off_topic'}]


def test_untitled_or_single_results_are_accepted_as_before(monkeypatch):
    async def read(url):
        return {'url': url, 'text': '搜索结果页正文。' * 30, 'search_links': ['https://one.example/page'], 'search_titles': ['无关标题']}

    monkeypatch.setattr(tools, 'read_public', read)
    result = asyncio.run(tools.search_public('关东煮'))
    assert result['channel'] == 'bing_html' and result['failures'] == []
    assert tools._title_hits('关东煮', ['', '  ']) is None


def test_feed_titles_are_judged_and_site_filters_are_not_query_words():
    assert not {'site', 'wiki', 'example'} & tools._query_terms('角色 作品 site:wiki.example')
    assert tools._query_terms('ぼっち 東京') >= {'ぼっ', 'っち', '東京'}
    assert tools._title_hits('Bass guitar for beginners', ['Best bass guitars', 'Beginner bass lessons']) == 2


def test_search_service_reports_the_new_channel_and_off_topic_skips():
    raw = {'links': ['https://ddg0.example/page'], 'channel': 'duckduckgo_lite', 'text': '正文',
           'failures': [{'channel': 'bing_html', 'status': 'off_topic'}, {'channel': 'bing_rss', 'status': 'unavailable'},
                        {'channel': 'elsewhere', 'status': 'unavailable'}, {'channel': 'bing_html', 'status': 'secret'}]}
    result = SearchService._normalize('关东煮', 'public', '', raw, 5)
    assert result['channel'] == 'duckduckgo_lite'
    assert result['failures'] == [{'channel': 'bing_html', 'status': 'off_topic'}, {'channel': 'bing_rss', 'status': 'unavailable'}]
