import json
import re


class Error(Exception):
    def __init__(self, code, **details):
        self.code, self.details = code, details


def invalid(field):
    raise Error('INVALID_INPUT', field=field)


def pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            invalid(key)
        result[key] = value
    return result


def load(path):
    try:
        with open(path, encoding='utf-8') as stream:
            return json.load(stream, object_pairs_hook=pairs,
                             parse_float=invalid, parse_constant=invalid)
    except (OSError, UnicodeError, ValueError, RecursionError):
        invalid('file')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def fields(value, names):
    if type(value) is not dict or set(value) != set(names.split()):
        invalid('fields')


def integer(value, lo, hi, field):
    if type(value) is not int or not lo <= value <= hi:
        invalid(field)


def boolean(value, field):
    if type(value) is not bool:
        invalid(field)


def identifier(value, field):
    if not isinstance(value, str) or not re.fullmatch('[A-Za-z0-9_-]{1,64}', value):
        invalid(field)


def seed(value):
    fields(value, 'scene mode rule_version seed')
    identifier(value['scene'], 'scene')
    version = value['rule_version']
    if type(version) is not int:
        invalid('rule_version')
    if version != 1:
        raise Error('UNSUPPORTED_VERSION')
    mode, data = value['mode'], value['seed']
    if mode not in ('joint', 'pipe', 'valve', 'cylinder'):
        invalid('mode')
    if mode == 'joint':
        if type(data) is not dict or not {'supply', 'cars'} <= set(data) or \
                set(data) - {'supply', 'cars', 'recovery', 'recovery_capacity'}:
            invalid('fields')
        integer(data['supply'], 0, 64, 'supply')
        cars = data['cars']
        if type(cars) is not list or not 1 <= len(cars) <= 12:
            invalid('cars')
        if 'recovery' in data:
            recovery = data['recovery']
            if type(recovery) is not dict or set(recovery) != {'capacity'}:
                invalid('recovery')
            integer(recovery['capacity'], 1, 8, 'recovery.capacity')
        if 'recovery_capacity' in data:
            integer(data['recovery_capacity'], 1, 8, 'recovery_capacity')
    elif mode == 'pipe':
        fields(data, 'supply cars')
        integer(data['supply'], 0, 64, 'supply')
        cars = data['cars']
        if type(cars) is not list or not 1 <= len(cars) <= 12:
            invalid('cars')
    else:
        cars = [data]
    names = {'joint': 'pipe aux cyl gap', 'pipe': 'pipe',
             'valve': 'pipe aux cyl', 'cylinder': 'cyl gap'}[mode]
    for car in cars:
        fields(car, names)
        for name, limit in [('pipe', 8), ('aux', 8), ('cyl', 6), ('gap', 4)]:
            if name in car:
                integer(car[name], 0, limit, name)
    return cars


MODES = {'step': ('joint',), 'pipe step': ('pipe',), 'valve step': ('valve',),
         'cylinder step': ('cylinder',), 'pipe set': ('joint', 'pipe'),
         'cylinder set': ('joint', 'valve', 'cylinder'), 'valve reset': ('joint', 'valve')}


def envelope(event):
    if type(event) is not dict:
        invalid('event')
    for field in ('scene', 'key'):
        identifier(event.get(field), field)


RECOVERY_STEP_KEYS = {
    'intake', 'recovery', 'split', 'intake_mode', 'recovery_mode', 'control',
    'source', 'use_recovery',
    'only_original', 'original_only', 'supply_only', 'recovery_only',
    'supply_in', 'recovery_in', 'from_supply', 'from_recovery',
}


def event_fields(op, event, count):
    if op == 'step':
        _step_fields(event)
        return
    extra = {'step': 'target', 'pipe step': 'target', 'valve step': 'pipe',
             'cylinder step': 'feed release', 'cylinder set': 'index blocked',
             'valve reset': 'index'}
    if op == 'pipe set':
        kind = event.get('kind')
        if kind not in ('edge', 'leak'):
            invalid('kind')
        names = 'kind index open' if kind == 'edge' else 'kind index rate'
    else:
        names = extra[op]
    fields(event, 'scene key expected_version expected_tick ' + names)
    for field in ('expected_version', 'expected_tick'):
        if type(event[field]) is not int or event[field] < 0:
            invalid(field)
    if 'index' in event:
        integer(event['index'], 0, count - (2 if event.get('kind') == 'edge' else 1), 'index')
    for field, cap in [('pipe', 8), ('target', 8), ('feed', 3), ('rate', 8)]:
        if field in event and (field != 'target' or event[field] is not None):
            integer(event[field], 0, cap, field)
    for field in ('open', 'blocked', 'release'):
        if field in event:
            boolean(event[field], field)
    if event.get('release') and event['feed']:
        invalid('feed')


def _step_fields(event):
    """Validation for the joint ``step`` op, including the optional intake directive."""
    required = {'scene', 'key', 'expected_version', 'expected_tick', 'target'}
    if type(event) is not dict or not required <= set(event) or \
            set(event) - required - RECOVERY_STEP_KEYS:
        invalid('fields')
    for field in ('expected_version', 'expected_tick'):
        if type(event[field]) is not int or event[field] < 0:
            invalid(field)
    target = event['target']
    if target is not None:
        integer(target, 0, 8, 'target')
    intake = event.get('intake')
    if intake is not None and not isinstance(intake, (dict, str)):
        invalid('intake')
    recovery_raw = event.get('recovery')
    if recovery_raw is not None and not isinstance(recovery_raw, (dict, str, int)):
        invalid('recovery')
    if isinstance(recovery_raw, int) and (isinstance(recovery_raw, bool) or recovery_raw < 0):
        invalid('recovery')
    if isinstance(intake, dict) and intake.get('mode') is not None and \
            not isinstance(intake['mode'], str):
        invalid('intake.mode')
    for field in ('supply_in', 'recovery_in', 'from_supply', 'from_recovery'):
        if field in event and (type(event[field]) is not int or event[field] < 0):
            invalid(field)
    for field in ('only_original', 'original_only', 'supply_only', 'recovery_only'):
        if field in event:
            boolean(event[field], field)
    if 'intake_mode' in event and not isinstance(event['intake_mode'], str):
        invalid('intake_mode')
    for field in ('recovery_mode', 'control', 'source'):
        if field in event and not isinstance(event[field], str):
            invalid(field)
    if 'use_recovery' in event:
        boolean(event['use_recovery'], 'use_recovery')
    split = event.get('split')
    if split is not None and type(split) is not dict:
        invalid('split')
