import asyncio

import pytest

from qunyu.db import Store
from shiori.chat import ChatService
from shiori.output import strip_reasoning_blocks
from shiori.settings import Settings


@pytest.mark.parametrize('text, expected', [
    ('<think>x</think>\r\n \n  你好  ', '  你好  '),
    ('<analysis>x</analysis>', ''),
    ('开头<think>未结束', '开头'),
    ('推理</analysis>\n你好', '你好'),
    ('<think>x</think>你<analysis>y</analysis>好', '你好'),
    ('< AnALysis mode="a">x</ ANALYSIS >你好', '你好'),
    ('<think>示例 `</think>` 继续</think>你好', '你好'),
    ('```xml\n<think>x</think>\n```', '```xml\n<think>x</think>\n```'),
    ('`<analysis>x</analysis>`', '`<analysis>x</analysis>`'),
    ('\n1 < 2 > 0 <thinking>', '\n1 < 2 > 0 <thinking>'),
])
def test_strip_reasoning_blocks(text, expected):
    assert strip_reasoning_blocks(text) == expected


def test_chat_sends_and_stores_only_public_text(tmp_path):
    class Provider:
        async def complete(self, messages, **kwargs):
            content = '<think>x</think>你好'
            return {'content': content, 'tool_calls': [], 'usage': {},
                    'message': {'role': 'assistant', 'content': content}}

    store = Store(tmp_path)
    chat = ChatService(store, Settings(tmp_path), Provider())

    async def scenario():
        result = await chat.respond('web:default', 'owner', '你好呀')
        assert result['reply'] == '你好'
        assert result['reply_parts'] == ['你好']
        assert store.get_message(result['message_id'])['content'] == '你好'
        await chat.close()

    asyncio.run(scenario())
