"""Bounded Planner decoding; formatting compatibility never invents a decision."""
from __future__ import annotations

import json


MAX_PLAN_CHARS = 16000
MAX_PLAN_DEPTH = 32
FIELDS = frozenset(('action', 'target_message_id', 'target_user_id',
                    'addressed_to_bot', 'intent', 'reason', 'needed_info', 'value',
                    'audience', 'speaker_intent'))
AUDIENCES = ('bot', 'member', 'group', 'none')
OPTIONAL = ('needed_info', 'value', 'audience', 'speaker_intent')


def response_format(mode):
    """Transport constraints supplement, never replace, local validation."""
    if mode in ('auto', 'json_object'):
        return {'type': 'json_object'}
    if mode != 'json_schema':
        return None
    return {'type': 'json_schema', 'json_schema': {'name': 'shiori_planner', 'strict': True,
        'schema': {'type': 'object', 'additionalProperties': False,
            'properties': {'action': {'type': 'string', 'enum': ['reply', 'skip']},
                'target_message_id': {'type': 'string'}, 'target_user_id': {'type': 'string'},
                'addressed_to_bot': {'type': 'boolean'}, 'intent': {'type': 'string'},
                'reason': {'type': 'string'}, 'value': {'type': 'integer'},
                'audience': {'type': 'string', 'enum': list(AUDIENCES)}, 'speaker_intent': {'type': 'string'},
                'needed_info': {'type': 'array', 'items': {'type': 'string'}}},
            'required': sorted(FIELDS)}}}


class PlanValidationError(ValueError):
    def __init__(self, code, field='', *, line=None, column=None):
        super().__init__('Planner 返回的计划格式无效，未据此生成回复。')
        self.code = code
        # Unknown JSON keys are untrusted text, unsuitable for diagnostics.
        self.field = field if field in FIELDS else ''
        self.line, self.column = line, column
        self.stage = 'parse' if code in ('invalid_json', 'duplicate_key', 'response_too_large', 'excessive_depth') else 'validation'


def _object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise PlanValidationError('duplicate_key', key)
        value[key] = item
    return value


def _constant(_):
    raise PlanValidationError('invalid_json')


def _decode(text):
    try:
        return json.loads(text, object_pairs_hook=_object, parse_constant=_constant)
    except json.JSONDecodeError as exc:
        raise PlanValidationError('invalid_json', line=exc.lineno, column=exc.colno) from None
    except RecursionError:
        raise PlanValidationError('excessive_depth') from None
    except ValueError as exc:
        if isinstance(exc, PlanValidationError):
            raise
        raise PlanValidationError('invalid_json') from None


def _escape_inner_quotes(text):
    """Escape double quotes inside a string that cannot be where it ends.

    Models quote chat lines with ASCII quotes inside a value, e.g.
    "在回应你说的"七个站"". A quote that ends a string is followed by , : } ]
    or the end; any other is taken as content. Only escaping changes, so the
    decision is still the model's own fields under the same validation.
    Linear: each lookahead skips only the whitespace right after one quote.
    """
    out, quoted, escaped, length = [], False, False, len(text)
    for index, char in enumerate(text):
        if not quoted:
            quoted = char == '"'
        elif escaped:
            escaped = False
        elif char == '\\':
            escaped = True
        elif char == '"':
            ahead = index + 1
            while ahead < length and text[ahead] in ' \t\r\n':
                ahead += 1
            if ahead < length and text[ahead] not in ',:}]':
                out.append('\\"')
                continue
            quoted = False
        out.append(char)
    return ''.join(out)


def parse_plan(text, *, message_id, user_id, source_ids=(), reactions=()):
    """`source_ids` are the messages answered together in this turn (debounced
    or merged); naming one of them is not a different target. `reactions` are
    the names this request allowed for `reaction`; anything else there is none."""
    if not isinstance(text, str):
        raise PlanValidationError('invalid_type')
    if len(text) > MAX_PLAN_CHARS:
        raise PlanValidationError('response_too_large')
    text = text.strip().lstrip('\ufeff').strip()
    # Avoid overlapping whitespace regexes: an unterminated fence containing
    # a long space run can otherwise monopolize the event loop before JSON
    # parsing or the asynchronous Planner deadline gets a chance to run.
    if text.startswith('```'):
        if len(text) < 6 or not text.endswith('```'):
            raise PlanValidationError('invalid_json')
        text = text[3:-3]
        if text[:4].casefold() == 'json':
            text = text[4:]
        text = text.strip()
    # Bound nesting before invoking the JSON decoder. Braces in strings are
    # ordinary content, including escaped quotes and backslashes.
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '{[':
            depth += 1
            if depth > MAX_PLAN_DEPTH:
                raise PlanValidationError('excessive_depth')
        elif char in '}]':
            depth -= 1
    try:
        choice = _decode(text)
    except PlanValidationError as exc:
        repaired = _escape_inner_quotes(text) if exc.code == 'invalid_json' else text
        if repaired == text:
            raise
        try:
            choice = _decode(repaired)
        except PlanValidationError:
            raise exc from None
    if not isinstance(choice, dict):
        raise PlanValidationError('invalid_shape')
    for field in ('action', 'target_message_id', 'target_user_id', 'addressed_to_bot', 'intent', 'reason'):
        if field not in choice:
            raise PlanValidationError('missing_field', field)
    if choice['action'] not in ('reply', 'skip'):
        raise PlanValidationError('invalid_action', 'action')
    # The target fields only echo the turn back. A long message ID is easy to
    # miscopy; a skip with a wrong echo still decides nothing, so it stays a
    # skip. A reply must name this turn's speaker and one of its messages.
    corrected = None
    sources = {message_id, *(key for key in source_ids if isinstance(key, str))}
    target = choice['target_message_id']
    if not isinstance(target, str) or target not in sources:
        if choice['action'] != 'skip':
            raise PlanValidationError('target_mismatch', 'target_message_id')
        corrected = 'skip'
    elif target != message_id:
        corrected = 'merged'
    if type(choice['target_user_id']) not in (str, int) or str(choice['target_user_id']) != str(user_id):
        if choice['action'] != 'skip':
            raise PlanValidationError('target_mismatch', 'target_user_id')
        corrected = 'skip'
    if type(choice['addressed_to_bot']) is not bool:
        raise PlanValidationError('invalid_type', 'addressed_to_bot')
    for field in ('intent', 'reason'):
        if not isinstance(choice[field], str):
            raise PlanValidationError('invalid_type', field)
    if choice['action'] == 'reply' and not choice['intent'].strip():
        raise PlanValidationError('empty_intent', 'intent')
    # Older prompts explicitly permitted omitting this optional local lookup.
    # Missing means no lookup; explicit null/other types remain invalid.
    needed = choice.get('needed_info', [])
    if not isinstance(needed, list) or not all(isinstance(item, str) for item in needed):
        raise PlanValidationError('invalid_type', 'needed_info')
    value = _value(choice.get('value'))
    # Who the message is for and what its speaker wants are hints for the
    # reply; an unusable hint is dropped rather than failing the whole plan.
    extra = {}
    if value is not None:
        extra['value'] = value
    if choice.get('audience') in AUDIENCES:
        extra['audience'] = choice['audience']
    if isinstance(choice.get('speaker_intent'), str) and choice['speaker_intent'].strip():
        extra['speaker_intent'] = choice['speaker_intent'].strip()[:200]
    if isinstance(choice.get('reaction'), str) and choice['reaction'].strip() in reactions:
        extra['reaction'] = choice['reaction'].strip()
    if corrected:
        # Downstream only ever acts on the current message and speaker.
        extra.update(target_message_id=message_id, target_user_id=user_id, target_corrected=corrected)
    return {key: choice[key] for key in FIELDS if key not in OPTIONAL} | {'needed_info': needed} | extra


def _value(value):
    """The 0—100 worth of speaking up. Missing means the model gave none."""
    if value is None:
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if type(value) not in (int, float) or value != value or value in (float('inf'), float('-inf')):
        raise PlanValidationError('invalid_type', 'value')
    return int(round(min(100, max(0, value))))
