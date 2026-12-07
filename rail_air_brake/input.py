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
    if mode in ('joint', 'pipe'):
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


def event_fields(op, event, count):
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
