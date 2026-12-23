"""Whether a reply that is being written can still be started over.

The conversation flow starts a reply over when the person it answers adds
something before its first word, and stops it when that person takes the
message back. What cannot be taken back is known only further down: the first
word or tool call coming from the model (provider) and a command or tool being
carried out (chat). They report it here; outside such a turn nothing happens.
"""
from contextlib import contextmanager
from contextvars import ContextVar

_turn = ContextVar('shiori_reply_turn', default=None)


class ReplyTurn:
    """One try at a reply."""
    __slots__ = ('begun', 'acted', 'ending', 'task', 'first')

    def __init__(self):
        self.begun = False     # the model has started to answer
        self.acted = False     # a command or tool was, or is being, carried out
        self.ending = ''       # why the flow stopped it: 'followup' or 'recalled'
        self.task = None
        self.first = None      # its first message, when that may go out early (early_part.FirstPart)

    def stop(self, ending):
        self.ending = ending
        self.task.cancel()


@contextmanager
def writing(turn):
    token = _turn.set(turn)
    try:
        yield
    finally:
        _turn.reset(token)


def first_part():
    turn = _turn.get()
    return turn.first if turn is not None else None


def reply_begun():
    turn = _turn.get()
    if turn is not None:
        turn.begun = True


def reply_acted(acted=True):
    turn = _turn.get()
    if turn is not None:
        turn.acted = acted
