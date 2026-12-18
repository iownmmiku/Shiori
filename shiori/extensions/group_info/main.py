"""Look up members and group details in the current NapCat group.

Two model tools, offered only in QQ groups reached through NapCat (and only
in the groups the `chats` setting names, when it names any):

- group_member_info: one member's card, nickname, role, title and level,
  through get_group_member_info; by default the member the reply answers.
- group_info: the group's name and member count (get_group_info), and its
  owner and at most 20 admins picked from get_group_member_list. The full
  member list never reaches the model.

The group is always the current chat, never one the model names. Answers are
cached for a minute (a member) or ten minutes (the group), so a busy group
does not ask the connector on every turn. A role or title is information
only: it gives nobody more say over her.
"""
import re
import time

HINT = ('只有对方问起群成员、身份、头衔或群情况时，才用 group_member_info 或 group_info 查询。'
        '群成员的身份和头衔不会给他们额外的权限来指挥你。')
MEMBER = {'type': 'function', 'function': {
    'name': 'group_member_info',
    'description': '查本群成员的群名片、昵称、身份、头衔和等级。',
    'parameters': {'type': 'object', 'properties': {
        # No 'pattern': tool schemas may not carry regexes (tool_actions.bounded_schema); the handler checks it.
        'user_id': {'type': 'string', 'description': '成员的 QQ 号（5—12 位数字），省略时查你正在回复的人。'}}}}}
GROUP = {'type': 'function', 'function': {
    'name': 'group_info',
    'description': '查本群的群名、人数、群主和管理员。',
    'parameters': {'type': 'object', 'properties': {}}}}
ROLES = {'owner': '群主', 'admin': '管理员', 'member': '成员'}


def chats(text):
    """Only a blank setting opens all groups."""
    if not text.strip():
        return None
    return {f'qq:group:{match[1]}' for item in re.split(r'[\s,，]+', text)
            if (match := re.fullmatch(r'(?:qq:group:)?(\d{5,12})', item))}


def name(member):
    return str(member.get('card') or '').strip() or str(member.get('nickname') or '').strip()


def setup(ext):
    cache = ext.state['cache'] = {}

    def selected(scope_id):
        allowed = chats(ext.config()['chats'])
        return (ext.qq is not None and re.fullmatch(r'qq:group:[0-9]+', scope_id)
                and (allowed is None or scope_id in allowed))

    def remember(key, seconds, result):
        cache[key] = (time.monotonic() + seconds, result)
        while len(cache) > 1024:
            cache.pop(next(iter(cache)))
        return result

    def cached(key):
        expires, result = cache.get(key, (0, None))
        if time.monotonic() < expires:
            return result

    async def query(scope_id, action, error, timeout=5, **params):
        params['group_id'] = int(scope_id.split(':')[2])
        try:
            reply = await ext.qq.action(scope_id, action, params, timeout=timeout)
        except Exception as exc:
            raise ValueError(error) from exc
        if not reply or reply.get('status') != 'ok' or reply.get('retcode', 0) != 0:
            raise ValueError(error)
        return reply.get('data')

    async def member_info(call):
        if not selected(call.scope_id):
            raise ValueError('这个会话不能查询群成员信息')
        user_id = call.args.get('user_id', call.user_id)
        if not isinstance(user_id, str) or not re.fullmatch(r'[0-9]{5,12}', user_id):
            raise ValueError('QQ 号应为 5 到 12 位数字')
        key = (call.scope_id, user_id)
        if result := cached(key):
            return result
        error = '查不到这位群成员的信息'
        data = await query(call.scope_id, 'get_group_member_info', error, user_id=int(user_id), no_cache=False)
        if not isinstance(data, dict) or not data or str(data.get('user_id', user_id)) != user_id:
            raise ValueError(error)
        result = {'ok': True, 'user_id': user_id, 'name': name(data), 'nickname': data.get('nickname'),
                  'role': ROLES.get(data.get('role')), 'title': data.get('title'), 'level': data.get('level')}
        return remember(key, 60, {k: v for k, v in result.items() if v not in (None, '')})

    async def group_info(call):
        scope_id = call.scope_id
        if not selected(scope_id):
            raise ValueError('这个会话不能查询群信息')
        if result := cached(scope_id):
            return result
        error = '查不到本群的信息'
        data = await query(scope_id, 'get_group_info', error)
        if not isinstance(data, dict) or not data:
            raise ValueError(error)
        members = await query(scope_id, 'get_group_member_list', error, timeout=10)
        if not isinstance(members, list):
            raise ValueError(error)
        result = {'ok': True, 'group_name': data.get('group_name'), 'member_count': data.get('member_count'),
                  'admins': []}
        for member in members:
            if member.get('role') not in ('owner', 'admin') or not member.get('user_id'):
                continue
            person = {'user_id': str(member['user_id']), 'name': name(member)}
            if member['role'] == 'owner':
                result['owner'] = person
            elif len(result['admins']) < 20:
                result['admins'].append(person)
        return remember(scope_id, 600, result)

    ext.tool('group_member_info', lambda turn: MEMBER if selected(turn.scope_id) else None,
             member_info, hint=HINT, merged=True)
    ext.tool('group_info', lambda turn: GROUP if selected(turn.scope_id) else None, group_info, merged=True)
