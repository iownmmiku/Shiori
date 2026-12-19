"""NapCat / SnowLuma OneBot v11 bridge. Reverse authentication belongs to API."""
from __future__ import annotations

import asyncio
import base64
import html
import json
import re
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from .social import IMAGE_ONLY_TEXT, ConversationFlow
from .settings import resolve_model, resolved_identity
from .output import OutputLimitError, split_transport_output
from .delivery import NOT_SENT
from .conversation_history import RECALLED_QUOTE, reply_targets
from .send_pacing import SendPacer, refusal
from .access import manager_for, private_allowed, chat_allowed
from .qq_diagnostics import QQDiagnostics, private_scope
from .timezones import config_zone, ingress_times


def share_card_text(raw):
    """One line for a QQ share card (an Ark `json` segment): where it is
    from, its title and its link. Such a card used to be dropped, so a
    shared bilibili video or article reached her as nothing at all."""
    try:
        card = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, RecursionError):
        return ''
    if not isinstance(card, dict):
        return ''
    meta = card.get('meta') if isinstance(card.get('meta'), dict) else {}
    item = next((value for value in meta.values() if isinstance(value, dict)), {})
    clean = lambda value: ' '.join(str(value or '').split()) if isinstance(value, (str, int, float)) else ''
    source, title, desc = clean(item.get('tag')), clean(item.get('title')), clean(item.get('desc'))
    if str(card.get('app') or '').startswith('com.tencent.miniapp'):
        # A mini-program card's title is the program (哔哩哔哩); its desc is what was shared.
        source, title, desc = title, desc, ''
    url = next((clean(item.get(key)) for key in ('qqdocurl', 'jumpUrl', 'jumpurl', 'url')
                if clean(item.get(key)).startswith(('https://', 'http://'))), '')
    if not title:
        title = re.sub(r'^\[[^\]]{1,12}\]', '', clean(card.get('prompt'))).strip()
    if not title and not url:
        return ''
    parts = ['[分享卡片' + ('·' + source[:20] if source else '') + ']', title[:120],
             desc[:160] if desc and desc != title else '', url[:600]]
    return ' '.join(part for part in parts if part)


IMAGE_RESOLVE_TIMEOUT = 10.0
QUOTE_CHARS = 300               # a quoted message, as the chat model is shown it
FORWARD_MAX_LINES, FORWARD_LINE_CHARS, FORWARD_MAX_CHARS = 30, 200, 3000
MAX_MESSAGE_IMAGES = 3  # pictures one QQ message can bring, a forwarded chat's included


class _RateLimited:
    """A part QQ refused for the group's per-minute limit; never delivered."""
    __slots__ = ('limit',)

    def __init__(self, limit):
        self.limit = limit

    def __bool__(self):
        return False


def _ids(value):
    if isinstance(value, str):
        value = re.split(r"[,，;\s]+", value)
    return {str(item).strip() for item in (value or [])}


def scope_value(scope, key, default=None):
    return scope.get(key, (scope.get('settings') or {}).get(key, default))


def is_quiet(scope, now=None, *, settings=None):
    """Quiet windows follow the configured calendar, defaulting to UTC+8."""
    start, end = scope_value(scope, 'quiet_start', ''), scope_value(scope, 'quiet_end', '')
    if not start or not end or not re.fullmatch(r'\d{2}:\d{2}', start + '') or not re.fullmatch(r'\d{2}:\d{2}', end + ''):
        return False
    current = (now or datetime.now(timezone.utc)).astimezone(config_zone(settings)).strftime('%H:%M')
    return start <= current < end if start < end else current >= start or current < end


class QQHandle:
    """What extensions may do with the QQ connection (ext.qq): send OneBot
    actions in a chat she may talk in, look up what a member is called, and
    hand a message into the normal reply flow. Extensions are trusted code;
    the checks here keep them to chats she is allowed to talk in."""

    def __init__(self, bridge, extension=''):
        self._bridge, self._extension = bridge, extension

    def bound(self, extension):
        return QQHandle(self._bridge, extension)

    @property
    def self_id(self):
        return self._bridge._self_id

    def _open(self, scope_id, user_id=None):
        bridge = self._bridge
        return (isinstance(scope_id, str) and bridge._allowed(scope_id, user_id)
                and scope_value(bridge.store.get_scope(scope_id), 'enabled', True))

    async def action(self, scope_id, action, params, *, timeout=4.0):
        """One OneBot action for this chat: the connector's whole answer, or None
        when it gave none within `timeout` seconds (0.5-15), there is no
        connection, or the chat is not one she may talk in."""
        if not isinstance(action, str) or not re.fullmatch(r'[a-z_]{1,64}', action) or not isinstance(params, dict):
            raise ValueError('OneBot 动作名或参数无效')
        if not self._open(scope_id):
            return None
        return await self._bridge._action(action, params, max(.5, min(15.0, float(timeout))))

    async def name(self, scope_id, user_id):
        """What a member goes by in this chat: from their last stored message,
        else from the connector, else the QQ number."""
        return await self._bridge._member_name(scope_id, str(user_id))

    async def deliver(self, scope_id, user_id, text, *, mention=True, wait=False):
        """Hand `text` to the normal reply flow as a message from this member.
        With `mention` it counts as an @ of her, so the chat's @ setting decides
        whether she answers; a private chat is always answered as usual."""
        user_id = str(user_id)
        text = str(text or '').strip()[:500]
        if not text or not user_id.isdigit() or not self._open(scope_id, user_id if ':private:' in scope_id else None):
            return {'accepted': False, 'code': 'not_allowed'}
        return await self._bridge._deliver(scope_id, user_id, text, mention=bool(mention), wait=wait,
                                           extension=self._extension)


class OneBotBridge:
    def __init__(self, store, settings, chat):
        self.store, self.settings, self.chat = store, settings, chat
        self.access = manager_for(settings, chat)
        self._socket = None
        # alerts.py listens here: True when the QQ link opens, False when it is lost.
        self.on_link = None
        self._mode = 'reverse'
        self._running = False
        self._forward_task = None
        self._events = set()
        self._pending = {}
        self._seen = OrderedDict()
        self._recalled = OrderedDict()   # taken back before they were stored (see _recall)
        self._last_reply = {}
        self._lock = asyncio.Lock()
        self._self_id = ''
        self._last_error = ''
        self._last_event_at = None
        self._last_connected_at = None
        self._outgoing = OrderedDict()
        self._diagnostics = QQDiagnostics(store, 'onebot')
        self._failure_feedback_at = {}
        self._pacer = SendPacer()
        self._pacer_loaded = False
        self._flow = ConversationFlow(store, settings, chat, self._emit, self._allowed, self._diagnostics.mark)
        self._flow.pace, self._flow.send_room = self._pace, self._send_room
        chat._onebot_image_resolver = self.resolve_images
        # Extensions reach QQ through this (extension_host.ExtensionContext.qq).
        host = getattr(chat, 'extensions', None)
        if host is not None:
            host.qq = QQHandle(self)
        if getattr(chat, 'character_schedule', None):
            from .schedule_delivery import ScheduleDelivery
            self._flow.schedule_delivery = ScheduleDelivery(self._flow, lambda: self.status().get('connected', False), prefix='qq:')

    def _config(self):
        return self.settings.get().get('onebot', {})

    def _enabled(self):
        cfg = self._config()
        return bool(cfg.get('enabled')) and cfg.get('adapter', 'napcat') in ('napcat', 'snowluma')

    def _report_link(self, up):
        if self.on_link is not None:
            try:
                self.on_link(up)
            except Exception:
                pass  # A listener cannot disturb the connection.

    def status(self):
        cfg = self._config()
        adapter = cfg.get('adapter', 'napcat')
        return {'adapter': adapter, 'label': {'napcat': 'NapCat · OneBot v11', 'snowluma': 'SnowLuma · OneBot v11', 'official': 'QQ 官方机器人'}.get(adapter, adapter),
                'enabled': self._enabled(), 'connected': self._socket is not None and self._enabled(),
                'mode': self._mode, 'reconnecting': bool(self._running and cfg.get('ws_url') and self._socket is None),
                'self_id': self._self_id, 'last_error': self._last_error,
                'last_event_at': self._last_event_at, 'last_connected_at': self._last_connected_at,
                **self._diagnostics.status(connected=self._socket is not None and self._enabled())}

    async def start(self):
        if self._running:
            return
        self._running = True
        if getattr(self._flow, 'schedule_delivery', None):
            await self._flow.schedule_delivery.start()
        if self._enabled() and self._config().get('ws_url'):
            self._forward_task = asyncio.create_task(self._forward_loop())

    async def stop(self):
        self._running = False
        if getattr(self._flow, 'schedule_delivery', None):
            await self._flow.schedule_delivery.stop()
        if self._forward_task:
            self._forward_task.cancel()
            await asyncio.gather(self._forward_task, return_exceptions=True)
            self._forward_task = None
        socket, self._socket = self._socket, None
        if socket:
            self._fail_pending(socket)
            await self._close(socket)
        for task in list(self._events):
            task.cancel()
        if self._events:
            await asyncio.gather(*self._events, return_exceptions=True)
        await self._flow.close()

    async def _close(self, socket, code=1000):
        try:
            await socket.close(code=code)
        except Exception:
            pass

    def _fail_pending(self, socket):
        for _, (bound_socket, future) in list(self._pending.items()):
            if bound_socket is socket and not future.done():
                future.set_result(None)

    async def attach(self, websocket):
        if not self._enabled():
            await self._close(websocket, 1008)
            return
        header_id = str(getattr(websocket, 'headers', {}).get('x-self-id', ''))
        if header_id.isdigit():
            self._self_id = header_id
        await self._read_connection(websocket, 'reverse')

    async def _read_connection(self, socket, mode):
        async with self._lock:
            if mode == 'forward' and self._socket is not None and self._mode == 'reverse':
                await self._close(socket)
                return
            previous, self._socket = self._socket, socket
            self._mode = mode
            self._last_connected_at = datetime.now(timezone.utc).isoformat()
            self._last_error = ''
        self._report_link(True)
        if previous is not None and previous is not socket:
            self._fail_pending(previous)
            await self._close(previous)
        try:
            bad_frames = 0
            while self._enabled() and self._socket is socket:
                try:
                    payload = await socket.receive_json() if hasattr(socket, 'receive_json') else json.loads(await socket.recv())
                except (json.JSONDecodeError, UnicodeError):
                    bad_frames += 1
                    self.store.add_event('qq_protocol_error','忽略了格式错误的连接器消息；未记录原始内容',consecutive_errors=bad_frames)
                    if bad_frames >= 3:
                        self._last_error='连接器连续发送无效JSON，请检查OneBot配置与连接器版本'
                        await self._close(socket,1008)
                        break
                    continue
                bad_frames = 0
                if not isinstance(payload, dict):
                    continue
                echo = str(payload.get('echo', ''))
                pending = self._pending.get(echo)
                if pending and pending[0] is socket:
                    if not pending[1].done():
                        timing = getattr(pending[1], '_shiori_ack_timing', None)
                        if timing is not None:
                            timing['received'] = time.perf_counter()
                        pending[1].set_result(payload)
                    continue
                # Reading must remain free to receive action echoes while replies run.
                if len(self._events) < 64:
                    task = asyncio.create_task(self.handle_event(payload, wait=False))
                    self._events.add(task)
                    task.add_done_callback(self._event_done)
                elif payload.get('post_type') == 'message':
                    self._diagnostics.message()
                    self._diagnostics.mark('ingress_busy')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._socket is socket:
                self._last_error = f'连接中断（{type(exc).__name__}）'
        finally:
            self._fail_pending(socket)
            if self._socket is socket:
                self._socket = None
                self._report_link(False)

    async def probe(self):
        """Read-only OneBot API roundtrip; this never sends a chat message."""
        socket = self._socket
        if socket is None or not self._enabled():
            return {'ok': False, 'message': '尚无可用的 OneBot WebSocket 连接'}
        echo = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[echo] = (socket, future)
        try:
            action = {'action': 'get_status', 'params': {}, 'echo': echo}
            if hasattr(socket, 'send_json'): await socket.send_json(action)
            else: await socket.send(json.dumps(action))
            result = await asyncio.wait_for(future, 5)
            ok = bool(result and result.get('status') == 'ok' and result.get('retcode') == 0)
            data = (result or {}).get('data') or {}
            return {'ok': ok, 'message': 'OneBot API Echo 往返通过' if ok else 'API 未返回成功回执，请检查连接器日志',
                    'online': data.get('online') if isinstance(data, dict) else None}
        except (TimeoutError, OSError, ConnectionError, RuntimeError):
            return {'ok': False, 'message': 'API Echo 超时或连接中断，请检查连接器的 API 响应与网络'}
        finally:
            self._pending.pop(echo, None)

    def _event_done(self, task):
        self._events.discard(task)
        if not task.cancelled() and task.exception():
            self.store.add_exception('qq_error', 'QQ 消息处理失败', task.exception())

    async def _forward_loop(self):
        delay = 1
        while self._running and self._enabled():
            cfg = self._config()
            url = cfg.get('ws_url', '')
            if not url:
                return
            if self._socket is not None:
                await asyncio.sleep(1)
                continue
            try:
                import websockets
                parsed = urlsplit(url)
                if parsed.scheme not in ('ws', 'wss') or not parsed.hostname:
                    raise ValueError('无效 WebSocket 地址')
                headers = {'Authorization': 'Bearer ' + cfg['access_token']} if cfg.get('access_token') else {}
                async with websockets.connect(url, additional_headers=headers, open_timeout=10,
                                              ping_interval=20, ping_timeout=20, max_size=8 * 1024 * 1024) as socket:
                    delay = 1
                    await self._read_connection(socket, 'forward')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f'正向连接失败（{type(exc).__name__}）'
            if self._running:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    def _rejection(self, scope_id, user_id=None):
        if not self._enabled():
            return 'connector_disabled'
        if self.settings.get().get('paused'):
            return 'paused'
        parts = scope_id.split(':')
        if len(parts) != 3 or parts[0] != 'qq' or not parts[2].isdigit():
            return 'invalid_scope'
        if parts[1] == 'group':
            return None if chat_allowed(self.settings.get(), 'onebot', 'group', parts[2]) else 'group_not_allowed'
        if parts[1] != 'private' or (user_id is not None and user_id != parts[2]):
            return 'invalid_scope'
        return None if private_allowed(self.settings.get(), 'onebot', parts[2]) else 'private_not_allowed'

    def _allowed(self, scope_id, user_id=None):
        return self._rejection(scope_id, user_id) is None

    async def resolve_images(self, scope_id, images, *, before_send=None):
        """Resolve connector-owned files after collection, under one deadline."""
        socket, instance = self._socket, self._self_id
        def current():
            if (socket is None or self._socket is not socket or self._self_id != instance
                    or not self._allowed(scope_id) or not scope_value(self.store.get_scope(scope_id), 'enabled', True)
                    or before_send is not None and not before_send()):
                raise ValueError('QQ 图片来源、连接或权限已变化，请重新发送图片。')
        if not isinstance(images, list) or not 1 <= len(images) <= 3:
            raise ValueError('每次最多解析 3 张 QQ 图片')
        current()
        async def resolve(image):
            if not image.startswith('onebot-image:'):
                return image
            match = re.fullmatch(r'onebot-image:(\d{1,20}):([a-zA-Z0-9][a-zA-Z0-9_.-]{5,255})', image)
            if not match or match[1] != instance:
                raise ValueError('QQ 图片不属于当前连接的机器人')
            current()
            echo = uuid.uuid4().hex
            future = asyncio.get_running_loop().create_future()
            self._pending[echo] = (socket, future)
            try:
                action = {'action': 'get_image', 'params': {'file': match[2]}, 'echo': echo}
                if hasattr(socket, 'send_json'):
                    await socket.send_json(action)
                else:
                    await socket.send(json.dumps(action))
                result = await future
                current()
                data = result.get('data') if isinstance(result, dict) else None
                url = data.get('url') if isinstance(data, dict) else None
                if (not isinstance(result, dict) or result.get('status') != 'ok' or result.get('retcode', 0) != 0
                        or not isinstance(url, str) or not url.startswith('https://') or len(url) > 3000):
                    raise ValueError('QQ 连接器未返回有效图片地址，请重新发送原图。')
                return url
            finally:
                self._pending.pop(echo, None)
                if not future.done():
                    future.cancel()
        tasks = []
        try:
            async with asyncio.timeout(IMAGE_RESOLVE_TIMEOUT):
                tasks = [asyncio.create_task(resolve(image)) for image in images]
                result = await asyncio.gather(*tasks)
                current()
                return result
        except (OSError, TimeoutError, RuntimeError) as exc:
            raise ValueError('QQ 图片解析超时或连接中断，请重新发送原图。') from exc
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _segments(payload):
        raw = payload.get('message') or payload.get('raw_message', '')
        if isinstance(raw, str):
            segments, offset = [], 0
            for match in re.finditer(r'\[CQ:(\w+)((?:,[^\]]*)?)\]', raw):
                segments.append({'type': 'text', 'data': {'text': html.unescape(raw[offset:match.start()])}})
                data = {}
                for part in match.group(2).lstrip(',').split(','):
                    key, sep, value = part.partition('=')
                    if sep:
                        data[key] = html.unescape(value)
                segments.append({'type': match.group(1), 'data': data})
                offset = match.end()
            segments.append({'type': 'text', 'data': {'text': html.unescape(raw[offset:])}})
        else:
            segments = raw if isinstance(raw, list) else []
        return segments

    @classmethod
    def _forwards(cls, payload):
        """The data of each forwarded-chat segment (合并转发) in a message."""
        return [segment.get('data') or {} for segment in cls._segments(payload)
                if isinstance(segment, dict) and segment.get('type') == 'forward']

    @classmethod
    def _message(cls, payload):
        segments = cls._segments(payload)
        text, images, mentions, reply_id = [], [], [], None
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            data = segment.get('data') or {}
            kind = segment.get('type')
            if kind == 'text':
                text.append(str(data.get('text', '')))
            elif kind == 'at':
                mentioned_id = str(data.get('qq', ''))
                mentions.append(mentioned_id)
                if mentioned_id != str(payload.get('self_id', '')):
                    text.append('@' + mentioned_id + ' ')
            elif kind == 'reply':
                reply_id = str(data.get('id', ''))
            elif kind == 'json':
                card = share_card_text(data.get('data'))
                if card:
                    text.append(('\n' if ''.join(text).strip() else '') + card)
            elif kind == 'image' and len(images) < MAX_MESSAGE_IMAGES:
                source = str(data.get('url') or data.get('file') or '')
                if source.startswith('http://'):
                    try: host=(urlsplit(source).hostname or '').lower()
                    except ValueError: host=''
                    if any(host==domain or host.endswith('.'+domain) for domain in ('qpic.cn','qq.com','qq.com.cn')):
                        source='https://'+source[len('http://'):]
                if source.startswith(('https://', 'http://', 'data:image/')) and len(source) <= 4 * 1024 * 1024:
                    images.append(source)
                elif re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{5,255}',source):
                    images.append('onebot-image:'+source)
        return ''.join(text).strip(), images, mentions, reply_id

    async def handle_event(self, payload, *, wait=True):
        if not isinstance(payload, dict):
            return
        self._last_event_at = datetime.now(timezone.utc).isoformat()
        message_times = ingress_times(payload.get('time'), received_at=self._last_event_at)
        if payload.get('self_id'):
            self._self_id = str(payload['self_id'])
        if payload.get('post_type') == 'notice':
            if payload.get('notice_type') in ('group_recall', 'friend_recall'):
                self._recall(payload)
            await self._notice(payload)
            return
        if payload.get('post_type') != 'message':
            if payload.get('post_type') == 'meta_event' and payload.get('meta_event_type') == 'heartbeat':
                self._diagnostics.heartbeat()
            return
        self._diagnostics.message()
        if not payload.get('self_id') and self._self_id:
            payload = dict(payload, self_id=self._self_id)
        user_id = str(payload.get('user_id', ''))
        if not user_id.isdigit():
            self._diagnostics.mark('invalid_sender')
            return
        if user_id == str(payload.get('self_id', '')):
            self._diagnostics.mark('self_message', user_id=user_id, emit=False)
            return
        message_type = payload.get('message_type')
        if message_type == 'group':
            target = str(payload.get('group_id', ''))
        elif message_type == 'private':
            target = user_id
        else:
            self._diagnostics.mark('unsupported_message', user_id=user_id)
            return
        scope_id = f'qq:{message_type}:{target}'
        trusted_identity = self.access.identity('onebot', user_id, str(payload.get('self_id', '')))
        # Manual mode records a candidate; a locally enabled 60-second pairing
        # window grants only the identity proven by this private ingress.
        binding_text, _, _, _ = self._message(payload)
        code = self.access.pairing_code(binding_text)
        if (code and message_type == 'private' and self._enabled() and not self.settings.get().get('paused')):
            if self.access.capture_pairing(code, trusted_identity, private=True):
                self.store.add_event('admin_pairing', '已处理QQ管理员配对消息，请在管理员页面查看绑定结果', platform='onebot', account_id=user_id)
                self._diagnostics.mark('admin_pairing', scope_id=scope_id, user_id=user_id, stage='command')
            return
        if self._enabled() and self._rejection(scope_id, user_id) != 'invalid_scope':
            display = payload.get('group_name', '') if message_type == 'group' else (payload.get('sender') or {}).get('nickname', '')
            self.store.discover_scope(scope_id, display)
        rejection = self._rejection(scope_id, user_id)
        if rejection:
            self._diagnostics.mark(rejection, scope_id=scope_id, user_id=user_id)
            return
        scope = private_scope(self.store, scope_id)
        if not scope_value(scope, 'enabled', True):
            self._diagnostics.mark('scope_disabled', scope_id=scope_id, user_id=user_id)
            return
        platform_id = str(payload.get('message_id', ''))
        event_key = (str(payload.get('self_id', '')), scope_id, platform_id)
        if platform_id:
            if event_key in self._seen:
                self._diagnostics.mark('duplicate_message', scope_id=scope_id, user_id=user_id, emit=False)
                return
            # Preserve deduplication across bridge restarts using stored provenance.
            duplicate = self.store.onebot_message_seen(scope_id, platform_id, event_key[0])
            self._seen[event_key] = time.monotonic()
            while len(self._seen) > 4096:
                self._seen.popitem(last=False)
            if duplicate:
                self._diagnostics.mark('duplicate_message', scope_id=scope_id, user_id=user_id, emit=False)
                return
        text, images, mentions, reply_id = self._message(payload)
        forwards = self._forwards(payload)
        if forwards:
            # A forwarded chat has no text of its own; without this it was dropped as empty.
            # Its first pictures go with it, in the same three-picture room as a plain message.
            expanded, inner = await self._forward_text(forwards[0], room=MAX_MESSAGE_IMAGES - len(images))
            text = f'{text}\n{expanded}' if text else expanded
            images = images + inner
        if any(image.startswith('onebot-image:') for image in images):
            # Persist the original attachment and collect the whole turn first.
            # A slow connector lookup must not let later text overtake its image.
            images = [f'onebot-image:{self._self_id}:{image[len("onebot-image:"):]}'
                      if image.startswith('onebot-image:') else image for image in images]
        if not text and not images:
            self._diagnostics.mark('empty_message', scope_id=scope_id, user_id=user_id)
            return
        text = text or IMAGE_ONLY_TEXT
        metadata = {**message_times, 'platform': 'qq', 'platform_message_id': platform_id,
                    'onebot_self_id': str(payload.get('self_id', '')), 'source_id': platform_id,
                    'sender_name': str((payload.get('sender') or {}).get('card') or (payload.get('sender') or {}).get('nickname') or user_id),
                    'is_owner': self.access.is_admin(trusted_identity), 'is_admin': self.access.is_admin(trusted_identity),
                    'trusted_identity':trusted_identity, 'images': images,
                    'mentioned_user_ids': [item for item in mentions if item != str(payload.get('self_id', ''))]}
        if message_type == 'group':
            metadata['group_id'] = target
        if reply_id:
            metadata['reply_to_id'] = reply_id
            metadata.update(self._reply_context(scope_id, reply_id))
            if 'reply_to_text' not in metadata:
                metadata.update(await self._fetch_quote(reply_id))
        mentioned = str(payload.get('self_id', '')) in mentions
        metadata['at_bot'] = mentioned
        command = getattr(self.chat, 'handle_platform_command', None)
        self._diagnostics.mark('accepted', scope_id=scope_id, user_id=user_id, emit=False)
        if command:
            result = await command(scope_id, user_id, text, metadata)
            if result is not None:
                self._diagnostics.mark('command', scope_id=scope_id, user_id=user_id, stage='command', emit=False)
                if result.get('reply'):
                    await self.send(scope_id, result['reply'], metadata=metadata)
                return
        if event_key in self._recalled:
            # Taken back while its quote or forwarded text was being fetched.
            self._diagnostics.mark('recalled', scope_id=scope_id, user_id=user_id, stage='skipped')
            return
        if hasattr(self.chat, 'observe'):
            try:
                result = await self._flow.handle(scope_id, user_id, text, images, metadata,
                                               direct=message_type == 'private' or mentioned,
                                               reply_to_bot=metadata.get('reply_to_bot', False), wait=wait)
                if result and result.get('accepted') is False:
                    self._diagnostics.mark(result['code'], scope_id=scope_id, user_id=user_id, stage='skipped')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.store.add_exception('qq_error', 'QQ 消息进入回复流程失败', exc, scope_id=scope_id)
                self._diagnostics.mark('reply_failed', scope_id=scope_id, user_id=user_id, stage='failed')
                await self._failure_feedback(scope_id, metadata)
            return
        # Compatibility with minimal legacy chat adapters that have no observed
        # message/debounce pipeline. The normal ChatService resolves later.
        if any(image.startswith('onebot-image:') for image in images):
            try:
                images = await self.resolve_images(scope_id, images)
                metadata['images'] = images
            except ValueError:
                await self.send(scope_id, '这张QQ图片暂时无法读取，请重新发送原图后重试。')
                return
        identity = resolved_identity(self.settings.get(), scope)
        reply = message_type == 'private' or (mentioned and identity['trigger_at'])
        if not reply:
            self.store.add_message(scope_id, user_id, 'user', text, **metadata)
            self._diagnostics.mark('planner_skip', scope_id=scope_id, user_id=user_id, stage='skipped')
            return
        self._last_reply[scope_id] = time.monotonic()
        if images and not resolve_model(self.settings.get(), 'chat', model_id=scope.get('model_id') or None).get('vision'):
            self.store.add_message(scope_id, user_id, 'user', text, **metadata)
            await self.send(scope_id, '当前模型尚未开启图片输入。请补充文字，或在本地设置中确认模型支持视觉后开启。')
            return
        try:
            result = await self.chat.respond(scope_id, user_id, text, images=images, metadata=metadata)
            if result.get('reply'):
                delivered = await self.send(scope_id, result['reply'])
                if not delivered:
                    self.store.add_event('qq_delivery', '回复未确认送达', scope_id=scope_id, message_id=result.get('message_id'))
            else:
                self._diagnostics.mark('reply_empty', scope_id=scope_id, user_id=user_id, stage='failed')
                await self._failure_feedback(scope_id, metadata)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.store.add_exception('qq_error', 'QQ 回复失败，请检查模型与连接', exc, scope_id=scope_id)
            self._diagnostics.mark('reply_failed', scope_id=scope_id, user_id=user_id, stage='failed')
            await self._failure_feedback(scope_id, metadata)

    def _recall(self, payload):
        """A message was taken back in QQ, by its sender or by a group administrator:
        nothing new is made from it, and a reply to it that has not gone out stops.
        Her own messages being taken back changes nothing here."""
        self_id, message_id = str(payload.get('self_id') or self._self_id or ''), str(payload.get('message_id') or '')
        user_id, group = str(payload.get('user_id') or ''), str(payload.get('group_id') or '')
        kind, target = ('group', group) if payload.get('notice_type') == 'group_recall' else ('private', user_id)
        if not message_id or not target.isdigit() or user_id == self_id:
            return
        scope_id = f'qq:{kind}:{target}'
        stored = self.store.onebot_message_id(scope_id, message_id, self_id)
        if stored is None:
            self._recalled[(self_id, scope_id, message_id)] = True
            while len(self._recalled) > 512:
                self._recalled.popitem(last=False)
            return
        try:
            if self.store.recall_message(scope_id, stored, by_other=str(payload.get('operator_id') or user_id) != user_id)['new']:
                self._flow.withdraw(scope_id, stored)
        except Exception as exc:
            self.store.add_exception('qq_error', '撤回的消息未能处理', exc, scope_id=scope_id)

    async def _notice(self, payload):
        """Hand a QQ notice in a chat she may talk in to the extensions that
        listen for one (a poke, for example). Shiori itself acts on none."""
        host = getattr(self.chat, 'extensions', None)
        if host is None or not host.hears_notices():
            return
        from .extension_host import Notice
        self_id = str(payload.get('self_id') or self._self_id or '')
        user_id, group = str(payload.get('user_id', '')), str(payload.get('group_id') or '')
        if not self_id or not user_id.isdigit():
            return
        if group.isdigit() and group != '0':
            scope_id = f'qq:group:{group}'
            rejection = self._rejection(scope_id)
        else:
            scope_id = f'qq:private:{user_id}'
            rejection = self._rejection(scope_id, user_id)
        if rejection or not scope_value(self.store.get_scope(scope_id), 'enabled', True):
            return
        kind = str(payload.get('notice_type') or '')[:40]
        if payload.get('sub_type'):
            kind += '/' + str(payload['sub_type'])[:40]
        try:
            await host.notify(Notice(scope_id, user_id, self_id, kind, json.loads(json.dumps(payload, default=str))))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.store.add_exception('qq_error', 'QQ 通知处理失败', exc, scope_id=scope_id)

    async def _member_name(self, scope_id, user_id):
        """What a member goes by: from their last stored message in this chat,
        else from the connector, else the QQ number."""
        for message in reversed(self.store.list_messages(scope_id, limit=200)):
            if message.get('role') == 'user' and str(message.get('user_id')) == user_id:
                name = ' '.join(str((message.get('metadata') or {}).get('sender_name') or '').split())
                if name:
                    return name[:40]
        parts = scope_id.split(':')
        if len(parts) == 3 and parts[2].isdigit() and user_id.isdigit():
            data = (await self._api('get_group_member_info', {'group_id': int(parts[2]), 'user_id': int(user_id)})
                    if parts[1] == 'group' else await self._api('get_stranger_info', {'user_id': int(user_id)}))
            if isinstance(data, dict):
                name = ' '.join(str(data.get('card') or data.get('nickname') or '').split())
                if name:
                    return name[:40]
        return user_id

    async def _deliver(self, scope_id, user_id, text, *, mention, wait, extension=''):
        """A message an extension hands in for a member (QQHandle.deliver)."""
        self_id = self._self_id
        identity = self.access.identity('onebot', user_id, self_id)
        now = datetime.now(timezone.utc).isoformat()
        metadata = {**ingress_times(None, received_at=now), 'platform': 'qq', 'onebot_self_id': self_id,
                    'sender_name': await self._member_name(scope_id, user_id), 'at_bot': mention,
                    'is_owner': self.access.is_admin(identity), 'is_admin': self.access.is_admin(identity),
                    'trusted_identity': identity, 'images': [], 'mentioned_user_ids': [],
                    'from_extension': extension or 'extension'}
        if scope_id.startswith('qq:group:'):
            metadata['group_id'] = scope_id.split(':')[2]
        if not hasattr(self.chat, 'observe'):
            return {'accepted': False, 'code': 'no_reply_flow'}
        private = scope_id.startswith('qq:private:')
        return await self._flow.handle(scope_id, user_id, text, [], metadata, direct=private or mention, wait=wait)

    async def _failure_feedback(self, scope_id, metadata):
        if not self._allowed(scope_id):
            return
        now = time.monotonic()
        if now - self._failure_feedback_at.get(scope_id, -float('inf')) < 30:
            return
        self._failure_feedback_at[scope_id] = now
        while len(self._failure_feedback_at) > 512:
            self._failure_feedback_at.pop(next(iter(self._failure_feedback_at)))
        await self.send(scope_id, '这次回复没能完成，请检查本地模型、预算与运行日志后再试。', metadata=dict(metadata, failure_feedback=True))

    async def _emit(self, scope_id, text, metadata):
        if metadata.get('sticker') or metadata.get('image'):
            return await self._send_part(scope_id,'',metadata=metadata)
        return await self.send(scope_id, text, metadata=metadata)

    def _reply_context(self, scope_id, platform_id):
        own = self._outgoing.get(str(platform_id)) == scope_id
        sent = next(((event.get('details') or {}) for event in self.store.list_events(limit=200)
                     if event.get('kind') == 'qq_sent' and (event.get('details') or {}).get('scope_id') == scope_id
                     and str((event.get('details') or {}).get('platform_message_id')) == str(platform_id)), None)
        own = own or sent is not None
        context, quoted = {'reply_to_bot': own}, None
        for message in reversed(self.store.list_messages(scope_id, limit=200)):
            if str((message.get('metadata') or {}).get('platform_message_id', '')) == str(platform_id):
                context.update(reply_to_source_id=message['id'], reply_to_user_id=message['user_id'])
                quoted = message
                break
        if quoted is None and sent and sent.get('assistant_message_id'):
            # Her own reply: the stored text, though it is not a source the planner links to.
            try:
                quoted = self.store.get_message(sent['assistant_message_id'])
            except KeyError:
                quoted = None
            if quoted is not None and quoted.get('scope_id') != scope_id:
                quoted = None
        if quoted is not None and quoted['id'] in self.store.recalled_messages(scope_id):
            context['reply_to_text'] = RECALLED_QUOTE      # and the connector is not asked for it
        elif quoted is not None:
            meta = quoted.get('metadata') or {}
            target = next(reply_targets(self.store, scope_id, quoted), None)
            if target:
                context['reply_to_target_name'] = target[0]
            context.update(reply_to_sender_name='你' if quoted.get('role') == 'assistant'
                           else str(meta.get('sender_name') or quoted.get('user_id') or '')[:40],
                           reply_to_text=' '.join(str(quoted.get('content') or '').split())[:QUOTE_CHARS],
                           reply_to_image_count=len(meta.get('images') or []) if quoted.get('role') == 'user' else 0)
        return context

    async def _api(self, action, params, timeout=4.0):
        """One read-only OneBot action: its data, or None when it fails or times out."""
        result = await self._action(action, params, timeout)
        if not isinstance(result, dict) or result.get('status') != 'ok' or result.get('retcode', 0) != 0:
            return None
        return result.get('data')

    async def _action(self, action, params, timeout=4.0):
        """One OneBot action: the connector's whole answer, or None when there was none."""
        socket = self._socket
        if socket is None:
            return None
        echo = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[echo] = (socket, future)
        try:
            request = {'action': action, 'params': params, 'echo': echo}
            if hasattr(socket, 'send_json'):
                await socket.send_json(request)
            else:
                await socket.send(json.dumps(request))
            result = await asyncio.wait_for(future, timeout)
        except (TimeoutError, OSError, ConnectionError, RuntimeError, ValueError):
            return None
        finally:
            self._pending.pop(echo, None)
            if not future.done():
                future.cancel()
        return result if isinstance(result, dict) else None

    async def _fetch_quote(self, platform_id):
        """Text of a quoted message the store does not have, asked from the connector.
        Its pictures are not used: only stored messages are trusted sources."""
        identifier = int(platform_id) if re.fullmatch(r'-?\d{1,20}', platform_id) else platform_id
        data = await self._api('get_msg', {'message_id': identifier})
        if not isinstance(data, dict):
            return {}
        text, images, _, _ = self._message({'message': data.get('message') or data.get('raw_message', ''),
                                            'self_id': self._self_id})
        sender = data.get('sender') if isinstance(data.get('sender'), dict) else {}
        own = str(sender.get('user_id') or data.get('user_id') or '') == str(self._self_id or '')
        name = '你' if own else str(sender.get('card') or sender.get('nickname') or sender.get('user_id') or '')[:40]
        if not text and not images:
            return {}
        return {'reply_to_sender_name': name, 'reply_to_text': ' '.join(text.split())[:QUOTE_CHARS],
                'reply_to_image_count': len(images), 'reply_to_unverified': True}

    async def _forward_text(self, data, room=0):
        """A forwarded chat as lines of “name：text”, read from the segment or the connector,
        and up to `room` of its pictures (they were only “[图片]” to the model before 12-12)."""
        nodes = data.get('content') if isinstance(data.get('content'), list) else None
        if nodes is None and data.get('id'):
            identifier = str(data['id'])
            result = await self._api('get_forward_msg', {'message_id': identifier, 'id': identifier})
            nodes = result.get('messages') if isinstance(result, dict) else result
        if not isinstance(nodes, list) or not nodes:
            return '【合并转发的聊天记录，内容读不到】', []
        lines, used, pictures = [], 0, []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            inner = node.get('data') if node.get('type') == 'node' and isinstance(node.get('data'), dict) else node
            sender = inner.get('sender') if isinstance(inner.get('sender'), dict) else {}
            name = str(sender.get('card') or sender.get('nickname') or inner.get('nickname') or inner.get('name')
                       or sender.get('user_id') or inner.get('user_id') or '某人')[:20]
            body = {'message': inner.get('message', inner.get('content', ''))}
            text, images, _, _ = self._message(body)
            nested = bool(self._forwards(body))
            line = f"{name}：{' '.join(text.split())[:FORWARD_LINE_CHARS]}{' [图片]' * len(images)}{' [合并转发]' if nested else ''}"
            if len(lines) >= FORWARD_MAX_LINES or used + len(line) > FORWARD_MAX_CHARS:
                lines.append(f'……后面还有 {len(nodes) - len(lines)} 条')
                break
            lines.append(line)
            used += len(line)
            pictures.extend(images[:max(0, room - len(pictures))])
        header = (f'【合并转发的聊天记录，附上了其中前 {len(pictures)} 张图片】' if pictures
                  else '【合并转发的聊天记录】')
        return header + '\n' + '\n'.join(lines), pictures

    async def send(self, scope_id, text, *, metadata=None):
        if not self._allowed(scope_id):
            return False
        scope = self.store.get_scope(scope_id)
        try:
            parts = split_transport_output(text, self.settings.get(), scope)
        except OutputLimitError:
            if not (metadata or {}).get('assistant_message_id'):
                self.store.add_message(scope_id, 'assistant', 'assistant', str(text), delivery_blocked=True)
            self.store.add_event('qq_delivery', '完整链接或代码超过本地发送长度上限，原文已保留', scope_id=scope_id)
            return False
        for index, part in enumerate(parts, 1):
            receipt = dict(metadata or {})
            if len(parts) > 1:
                receipt['output_part'] = {'index': index, 'total': len(parts)}
            sent = await self._send_part(scope_id, part, metadata=receipt)
            if not sent:
                return sent
        return bool(parts)

    def _limits(self):
        """Limits refused within the last day survive a restart."""
        if not self._pacer_loaded:
            self._pacer_loaded = True
            since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec='microseconds').replace('+00:00', 'Z')
            try:
                with self.store._lock:
                    rows = self.store._conn.execute(
                        "SELECT data FROM events WHERE kind='qq_rate_limited' AND created_at>=? ORDER BY created_at",
                        (since,)).fetchall()
                for (data,) in rows:
                    details = json.loads(data).get('details') or {}
                    if isinstance(details.get('scope_id'), str) and type(details.get('limit')) is int and 1 <= details['limit'] <= 60:
                        self._pacer.learn(details['scope_id'], details['limit'])
            except Exception:
                pass  # Missing history only means the limit is learned again.
        return self._pacer

    def _count_send(self, scope_id):
        if ':group:' in scope_id:
            self._pacer.record(scope_id)

    def _send_room(self, scope_id):
        return self._limits().room(scope_id) if ':group:' in scope_id else None

    async def _pace(self, scope_id):
        """Wait until the group's learned per-minute limit has room."""
        if ':group:' not in scope_id:
            return 0.0
        pacer, waited = self._limits(), 0.0
        while waited < 3 * pacer.window and (delay := pacer.delay(scope_id)) > 0:
            await asyncio.sleep(delay)
            waited += delay
        return waited

    async def _send_part(self, scope_id, text, *, metadata=None):
        sticker = (metadata or {}).get('sticker') or (metadata or {}).get('image')
        if not self._allowed(scope_id) or self._socket is None or not str(text).strip() and not sticker:
            return False
        waited = await self._pace(scope_id)
        result = await self._send_once(scope_id, text, metadata, waited)
        if not isinstance(result, _RateLimited):
            return result
        # QQ refused this part for the group's rate limit, so it was never
        # delivered. Send it once more after the window has room, while the
        # caller still wants it; a second refusal is final.
        waited = await self._pace(scope_id)
        guard = (metadata or {}).get('send_current')
        if not self._allowed(scope_id) or callable(guard) and not guard():
            self.store.add_event('qq_delivery', '限速等待后本段已不再需要发送；确认未送达', scope_id=scope_id,
                                 assistant_message_id=(metadata or {}).get('assistant_message_id'),
                                 output_part=(metadata or {}).get('output_part'), delivery_status='not_sent')
            return NOT_SENT
        result = await self._send_once(scope_id, text, metadata, waited, retry=True)
        return NOT_SENT if isinstance(result, _RateLimited) else result

    async def _send_once(self, scope_id, text, metadata, waited=0.0, *, retry=False):
        """One dispatch: True, False (delivery unknown), NOT_SENT (refused),
        or _RateLimited when QQ refused it for the group's rate limit."""
        started = time.perf_counter()
        sticker = (metadata or {}).get('sticker')
        if not self._allowed(scope_id) or self._socket is None:
            return False
        try:
            scope = self.store.get_scope(scope_id)
        except KeyError:
            return False
        if not scope_value(scope, 'enabled', True):
            return False
        _, kind, target = scope_id.split(':')
        params = {kind + '_id' if kind == 'group' else 'user_id': int(target),
                  'message': [{'type': 'text', 'data': {'text': str(text)}}]}
        if sticker:
            try:
                guard=(metadata or {}).get('sticker_current')
                if callable(guard) and not guard(): return False
                _,raw=self.chat.stickers.payload(sticker['id'],scope_id,sticker['version'])
                params['message']=[{'type':'image','data':{'file':'base64://'+base64.b64encode(raw).decode()}}]
            except (KeyError,ValueError,AttributeError,TypeError): return False
        elif (metadata or {}).get('image'):
            # A picture from an extension (image generation, say), sent on its own after the text.
            guard = (metadata or {}).get('image_current')
            if callable(guard) and not guard(): return False
            try:
                from .outgoing_image import onebot_image
                raw = await asyncio.to_thread(onebot_image, metadata['image'])
            except Exception as exc:
                self.store.add_exception('qq_delivery', '生成的图片无法转换为可发送的格式', exc, scope_id=scope_id)
                return False
            params['message'] = [{'type': 'image', 'data': {'file': 'base64://' + base64.b64encode(raw).decode()}}]
        socket = self._socket
        echo = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        ack_timing = {}
        future._shiori_ack_timing = ack_timing
        self._pending[echo] = (socket, future)
        write_started, write_finished, dispatched = started, None, False
        def timings():
            now = time.perf_counter()
            received = ack_timing.get('received')
            values = {'send_total_ms': round((now - started) * 1000, 2),
                      'preflight_ms': round((write_started - started) * 1000, 2)}
            if write_finished is not None:
                values.update(socket_write_ms=round((write_finished - write_started) * 1000, 2),
                              ack_wait_ms=round(max(0, (received or now) - write_finished) * 1000, 2))
            if received is not None:
                values['ack_resume_ms'] = round(max(0, now - received) * 1000, 2)
            if waited:
                values['rate_wait_ms'] = round(waited * 1000, 2)
            return values
        part = {'assistant_message_id': (metadata or {}).get('assistant_message_id'),
                'output_part': (metadata or {}).get('output_part')}
        try:
            action = {'action': 'send_group_msg' if kind == 'group' else 'send_private_msg', 'params': params, 'echo': echo}
            write_started = time.perf_counter()
            # Once handed to the transport a cancelled send has unknown delivery,
            # even if the caller has not yet received the connector's echo.
            dispatched = True
            timeout = float(self._config().get('action_timeout_seconds', 30))
            # Backpressure can stall the write itself. One deadline bounds both
            # dispatch and its receipt; an uncertain write is never replayed.
            async with asyncio.timeout(max(0.01, min(timeout, 60))):
                if hasattr(socket, 'send_json'):
                    await socket.send_json(action)
                else:
                    await socket.send(json.dumps(action, ensure_ascii=False))
                write_finished = time.perf_counter()
                result = await future
            confirmed = bool(result and result.get('status') == 'ok' and result.get('retcode') == 0
                             and isinstance(result.get('data'), dict) and result['data'].get('message_id') is not None)
            refused, limit = refusal(result)
            if confirmed or not refused:
                self._count_send(scope_id)  # accepted, or possibly delivered
            if not confirmed:
                code = result.get('retcode') if isinstance(result, dict) else None
                code = str(code)[:16] if isinstance(code, (int, float)) else None
                self._last_error = '连接器未确认送达' + (f'（retcode={code}）' if code is not None else '')
                self._diagnostics.mark('send_failed', scope_id=scope_id, stage='failed')
                if limit and ':group:' in scope_id:
                    wait = self._pacer.refused(scope_id, limit)
                    self._last_error = f'QQ 群限速：每分钟最多 {limit} 条'
                    self.store.add_event('qq_rate_limited',
                                         '群限速再次拒收本段，确认未送达；不再重试' if retry else
                                         f'群限速拒收本段（每分钟 {limit} 条），确认未送达；约 {round(wait)} 秒后重发一次',
                                         scope_id=scope_id, limit=limit, wait_seconds=round(wait, 1), retry=retry,
                                         platform_code=code, send_timing=timings(), delivery_status='not_sent', **part)
                    return _RateLimited(limit)
                if refused:
                    reason = str(result.get('wording') or result.get('message') or '')[:160]
                    self.store.add_event('qq_delivery', 'QQ 拒收本段，确认未送达', scope_id=scope_id, platform_code=code,
                                         reason=reason, send_timing=timings(), delivery_status='not_sent', **part)
                    return NOT_SENT
                self.store.add_event('qq_delivery', 'QQ 发送结果未确认；请勿自动重复发送', scope_id=scope_id,
                                     platform_code=code, send_timing=timings(), **part)
            else:
                self._diagnostics.mark('reply_failed' if (metadata or {}).get('failure_feedback') else 'sent', scope_id=scope_id,
                                       stage='failed' if (metadata or {}).get('failure_feedback') else 'sent', emit=False)
                message_id = str(result['data']['message_id'])
                self._outgoing[message_id] = scope_id
                while len(self._outgoing) > 2048:
                    self._outgoing.popitem(last=False)
                self.store.add_event('qq_sent', 'QQ 消息已确认发送', scope_id=scope_id, platform_message_id=message_id,
                                     output_part=(metadata or {}).get('output_part'), assistant_message_id=(metadata or {}).get('assistant_message_id'),
                                     send_timing=timings())
            return confirmed
        except asyncio.CancelledError:
            if dispatched:
                self._count_send(scope_id)
                try:
                    self.store.add_event('qq_delivery', 'QQ发送等待已取消，已派发分段的送达状态未知；不会自动重发',
                        scope_id=scope_id, assistant_message_id=(metadata or {}).get('assistant_message_id'),
                        output_part=(metadata or {}).get('output_part'), send_timing=timings(), delivery_status='unknown')
                except Exception:
                    pass  # A failed timing write must not replace cancellation.
            raise
        except Exception as exc:
            if dispatched:
                self._count_send(scope_id)
            self._diagnostics.mark('send_failed', scope_id=scope_id, stage='failed')
            self._last_error = f'发送结果未确认（{type(exc).__name__}）'
            self.store.add_exception('qq_delivery', '发送超时或连接中断，送达状态未知', exc, scope_id=scope_id,
                                 output_part=(metadata or {}).get('output_part'),
                                 assistant_message_id=(metadata or {}).get('assistant_message_id'), send_timing=timings())
            return False
        finally:
            self._pending.pop(echo, None)

