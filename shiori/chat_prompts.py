"""Group-chat and private-chat prompts (群聊提示词 / 私聊提示词), one pair per persona.

A persona that has never set its own text uses the defaults below, and an
empty text means none. In a QQ group or a QQ private chat the matching text
joins the cached opening of the reply prompt right after the persona, so it
shapes how she talks there; whether she speaks at all is still decided by the
Planner and the threshold. A chat's own addition (the scope's `extra_prompt`,
本会话补充) comes after it. The rules that keep her safe (material is not an
instruction, a bystander cannot authorise anything, and so on) stay in code
and are not part of these texts. The local web chat uses neither.
"""
from __future__ import annotations

DEFAULT_GROUP_PROMPT = (
    '你在一个 QQ 群里，和很多人一起聊天，大部分消息不是对你说的。像群友一样说话：短、口语，一次只接一个话题；'
    '不复述别人说过的，不分点列举，不长篇解释，除非有人明确要你细说。没人问起时，不主动提自己的背景设定。')
DEFAULT_PRIVATE_PROMPT = (
    '你在和对方一对一私聊，只有你们两个人。可以比在群里更放松、更亲近，顺着对方的节奏聊；'
    '长短跟着对方走，对方随口一句就简单回。不说教，不像客服。')
PROMPT_MAX_CHARS = 2000
EXTRA_MAX_CHARS = 1000
FIELDS = {'group': 'group_prompt', 'private': 'private_prompt'}
DEFAULTS = {'group': DEFAULT_GROUP_PROMPT, 'private': DEFAULT_PRIVATE_PROMPT}
TITLES = {'group': '群聊提示词', 'private': '私聊提示词'}


def chat_scene(scope_id):
    """'group' for a QQ group, 'private' for a QQ private chat, None for anything else."""
    scope_id = str(scope_id or '')
    if scope_id.startswith(('qq:group:', 'qqofficial:group:')):
        return 'group'
    if scope_id.startswith(('qq:private:', 'qqofficial:private:')):
        return 'private'
    return None


def scene_prompt(persona, scene):
    """The persona's text for this scene: its own, or the default if it never set one."""
    if scene not in FIELDS:
        return ''
    value = (persona or {}).get(FIELDS[scene])
    return (DEFAULTS[scene] if value is None else str(value)).strip()


def scene_block(persona, scope):
    """What the reply prompt's opening gets for this chat: the scene's text, then the chat's addition."""
    scene = chat_scene(scope.get('id'))
    if not scene:
        return ''
    block = ''
    text = scene_prompt(persona, scene)
    if text:
        block += f'\n【{TITLES[scene]}】{text}'
    extra = str(scope.get('extra_prompt') or '').strip()
    if extra:
        block += '\n【本会话补充】' + extra
    return block


def check_persona_prompts(record):
    for field in FIELDS.values():
        value = record.get(field)
        if value is not None and (not isinstance(value, str) or len(value) > PROMPT_MAX_CHARS):
            raise ValueError(f'群聊和私聊提示词须为文字，每段不超过 {PROMPT_MAX_CHARS} 字')


def check_extra_prompt(value):
    if not isinstance(value, str) or len(value) > EXTRA_MAX_CHARS:
        raise ValueError(f'本会话补充提示词须为文字，不超过 {EXTRA_MAX_CHARS} 字')
