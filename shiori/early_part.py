"""The first message of a reply goes out while the model still writes the rest (边写边发).

A reply is usually several messages with blank lines between them, and all of them used to wait for its
last word. On the server from 2026-12-21 to 12-23 half of the first messages took over 13 seconds and a
tenth over 34; sent as soon as they were complete, that would have been about 11 and 23.

With `output.send_early` the first one is sent as soon as the text after it begins. `_respond` (chat.py)
says how the text so far would be cleaned and cut, the provider passes on what the model writes, and the
conversation flow (social.py) sends the message after the checks that every finished reply goes through.

From then on the reply is committed: the request is not repeated and no other model takes over. If the
model breaks off, the reply ends with the paragraphs it had finished. If it may not go on (its message
was taken back, somebody said stop, the content filter stepped in), it ends with what was sent. What was said is
stored either way, under the ID its first message was sent with.
"""
from __future__ import annotations

import asyncio
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import uuid4

from .delivery import NOT_SENT
from .output import (_REASONING_TAG, _authored_boundaries, _unprotected_matches, model_reply_parts, output_config,
                     prepare_reply, remove_parenthetical_content, reply_char_count)

HOLD_SECONDS = 15.0     # how long the chat's other messages wait for the rest of this reply
MAX_LOOKS = 40          # paragraphs after which the text is not searched for a first message any more
_MORE = re.compile(r'\n[ \t]*\r?\n\s*\S')       # a blank line, and the text after it has begun
_BLANK_LINE = re.compile(r'[^\S\n]*\n[^\S\n]*\n')
_OPENING = re.compile('[(（]')
_listener = ContextVar('shiori_early_part', default=None)


def sends_early(config, scope=None):
    """Whether this chat gets the first message early: it needs replies of several messages, cut at blank lines."""
    options = output_config(config, scope)
    return options['send_early'] and options['enabled'] and options['mode'] == 'model' and options['max_parts'] > 1


def plain_answer(text):
    """Whether a model's whole answer has no thoughts in it. Some models close them with a tag they never
    opened, so that until then their thoughts look like the beginning of the answer."""
    return not _REASONING_TAG.search(text)


def first_message(text, config, scope=None):
    """(how `text` begins, prepare_reply's result for that) once the first paragraph is complete and nothing
    written later can change it, else None. `text` is what has been written, cleaned as the whole reply will
    be. In a finished reply with more paragraphs than messages allowed, neighbours share a message. Here the
    first paragraph goes out alone, and the others share the messages that are left (`whole`)."""
    if text.startswith(('{', '[')):
        return None             # it may turn out to be a JSON document, which is one message
    options = output_config(config, scope)
    for boundary in _authored_boundaries(text):
        if not text[boundary.end():].strip():
            return None
        head = text[:boundary.start()].rstrip()
        if options['remove_parentheses'] and any(_unprotected_matches(remove_parenthetical_content(head), _OPENING)):
            return None         # the bracket may close further on, and take out all it encloses
        prepared = prepare_reply(head, config, scope)
        parts = prepared['reply_parts']
        if not parts:
            continue            # only an aside in brackets, which is taken out
        if len(parts) > 1 or len(parts[0]) > options['platform_max_chars']:
            return None
        return head, prepared
    return None


class FirstPart:
    """The first message of one try at a reply.

    `waiting` for the model to complete it, `ready` to go, `sending`, `done`; or `closed`, when it goes out
    with the rest as usual.
    """

    def __init__(self):
        self.message_id = str(uuid4())          # of the stored reply; the sent message names it already
        self.state = 'waiting'
        self.changed = asyncio.Event()          # set while it is ready, and once nothing more will come of it
        self.head, self.prepared = '', None     # what the reply begins with, and the message that makes
        self.delivered = None                   # what the bridge said: True, NOT_SENT, or False when nobody can tell
        self.sent_at = None
        self.stored = False
        # From _respond: how to cut the text so far, whether the reply may still go out, how to store what was said.
        self.cut = self.check = self.store_said = None
        self.requests = self.request = 0        # the reply's requests so far, and the one it came from
        self.written = ''                       # in the present request
        self._open, self._looked, self._looks = False, 0, 0
        self._lock = self._timer = None

    @property
    def text(self):
        return self.prepared['reply_parts'][0]

    @property
    def taken(self):
        return self.state in ('sending', 'done')

    @property
    def said(self):
        """It is in the chat, as far as anybody can tell."""
        return self.state == 'done' and self.delivered is not NOT_SENT

    # What the model writes (provider, model_stream)

    def start(self, plain):
        """A model is about to answer; what another one wrote is void. `plain`: see plain_answer."""
        self.stop()
        self.written, self._open, self._looked, self._looks = '', plain, 0, 0

    def feed(self, text):
        """The next piece of the answer."""
        self.written += text
        if not self._open or self.state != 'waiting':
            return
        found = list(_MORE.finditer(self.written, self._looked))
        if not found:
            return
        self._looked = found[-1].end() - 1
        self._looks += 1
        self._open = self._looks < MAX_LOOKS
        try:
            message = self.cut(self.written)
        except Exception:
            self._open = False      # the finished reply meets the same trouble and reports it
            return
        if message:
            (self.head, self.prepared), self.request, self.state = message, self.requests, 'ready'
            self.changed.set()

    def stop(self):
        """No message is taken from this answer any more: it became a tool call, was refused, or is complete."""
        self._open = False
        if self.state == 'ready':
            self.state = 'waiting'
            self.changed.clear()

    # Sending it (social)

    def take(self):
        self.state = 'sending'

    def settle(self, delivered):
        self.state, self.delivered = 'done', delivered
        if delivered:
            self.sent_at = time.monotonic()

    def hold(self, lock, seconds=None):
        """Keep the chat's output lock, so that nobody's message comes between this one and the rest, for a while."""
        self._lock = lock
        self._timer = asyncio.get_running_loop().call_later(HOLD_SECONDS if seconds is None else seconds, self.release)

    def holding(self, lock):
        return self._lock is lock

    def keep_holding(self):
        """The rest is going out now. Whether the lock is still held; from here on it is until `release`."""
        if self._timer is not None:
            self._timer.cancel()
        return self._lock is not None

    def release(self):
        if self._timer is not None:
            self._timer.cancel()
        lock, self._lock, self._timer = self._lock, None, None
        if lock is not None:
            lock.release()

    # The rest of the reply (chat)

    def close(self):
        """It goes out with the rest, unless it is on its way already. Returns whether it is."""
        if not self.taken:
            self.state = 'closed'
        self.changed.set()
        return self.taken

    def finished(self):
        """The paragraphs the model had completed when it broke off."""
        ends = [boundary.start() for boundary in _authored_boundaries(self.written)]
        return self.written[:ends[-1]] if ends else ''

    def rest(self, reply):
        """What is left to say of the finished `reply`, and whether that goes on from this message. It is all of
        it, and does not, when `reply` came from a later request, after a tool, or when the model has closed its
        thoughts only now, so that this message was one of them."""
        following = reply[len(self.head):]
        if reply.startswith(self.head) and (not following.strip() or _BLANK_LINE.match(following)):
            return following.strip(), True
        return reply, False

    def whole(self, rest, config, scope=None, *, generated=True):
        """prepare_reply's result for this message and the rest. The limits of a reply count it in."""
        options = output_config(config, scope)
        following = {'reply_parts': []}
        if rest and not generated:
            following['reply_parts'] = model_reply_parts(rest, config, scope)
        elif rest:
            left = max(0, options['reply_max_chars'] - reply_char_count(self.text))     # 0: no limit, or nothing left of it
            following = prepare_reply(rest, {'output': dict(options, max_parts=options['max_parts'] - 1, reply_max_chars=left)})
            if options['reply_max_chars'] and not left:
                following['output_adjustment']['limited'] = bool(following['reply_parts'])
                following['reply_parts'] = []
        parts = [self.text, *following['reply_parts']]
        adjustments = [part.get('output_adjustment', {}) for part in (self.prepared, following)]
        adjusted = {key: any(item.get(key) for item in adjustments) for key in ('limited', 'removed_parentheses')}
        # Made of its messages, so that it is never cut in another way later (split_output).
        return {'reply': '\n\n'.join(parts), 'reply_parts': parts, 'output_adjustment': adjusted, 'output_filtered': False,
                **({'original_reply': '\n\n'.join(filter(None, (self.head, rest)))} if any(adjusted.values()) else {})}


@contextmanager
def listening(part):
    """While this request of the reply runs, `part` hears what the model writes. Other requests, such as a
    tool's own, are not listened to."""
    if part is None:
        yield
        return
    part.requests += 1
    part.written = ''
    token = _listener.set(part)
    try:
        yield
    finally:
        _listener.reset(token)
        part.stop()


def listener():
    return _listener.get()
