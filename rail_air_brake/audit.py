import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .input import Error
from .store import Store, response


def difference(expected, actual, path):
    if type(expected) is not type(actual):
        return path, expected, actual
    if isinstance(expected, dict):
        for key in sorted(expected.keys() | actual.keys()):
            if key not in expected or key not in actual:
                return f'{path}.{key}', expected.get(key), actual.get(key)
            found = difference(expected[key], actual[key], f'{path}.{key}')
            if found:
                return found
    elif isinstance(expected, list):
        for i, (left, right) in enumerate(zip(expected, actual)):
            found = difference(left, right, f'{path}[{i}]')
            if found:
                return found
        if len(expected) != len(actual):
            return path + '.length', len(expected), len(actual)
    elif expected != actual:
        return path, expected, actual
    return None


def verify(store, name):
    with store.transaction():
        source = dict(store.current(name))
        events = [dict(row) for row in store.db.execute(
            'SELECT * FROM events WHERE scene=? ORDER BY version', (name,))]
        entries = [dict(row) for row in store.db.execute(
            'SELECT version,ordinal,body FROM entries WHERE scene=? ORDER BY version,ordinal', (name,))]
        entities = store.entities(name, decode=decode)
        schema = [row[0] for row in store.db.execute('SELECT version FROM metadata ORDER BY version')]
    entries_by_version = {}
    for row in entries:
        entries_by_version.setdefault(row['version'], []).append(row)

    def compare(expected, actual, field, version):
        found = difference(expected, actual, field)
        if found:
            path, left, right = found
            raise Error('INVARIANT', scene=name, version=source['version'],
                        divergence=dict(version=version, field=path, expected=left, actual=right))

    compare([1], schema, 'schema', 0)
    with TemporaryDirectory(prefix='rail-audit-') as temp, Store(Path(temp) / 'replay.sqlite') as replay:
        replay.initialize()
        try:
            replay.create(json.loads(source['seed']))
            start = dict(replay.current(name))
        except (Error, ValueError, TypeError) as exc:
            raise Error('INVARIANT', scene=name, version=source['version'],
                        divergence=dict(version=0, field='seed')) from exc
        for field in ('seed', 'mode', 'rule', 'count'):
            compare(start[field], source[field], 'scene.' + field, 0)
        for version, event in enumerate(events, 1):
            compare(version, event['version'], 'event.version', version)
            try:
                payload = json.loads(event['payload'])
                if not isinstance(payload, dict) or payload.get('scene') != name:
                    raise Error('INVALID_INPUT')
                replay.submit(event['op'], payload)
            except (Error, ValueError, TypeError) as exc:
                raise Error('INVARIANT', scene=name, version=source['version'],
                            divergence=dict(version=version, field='event.payload',
                                            reason=getattr(exc, 'code', 'INVALID_JSON'))) from exc
            rebuilt_row = replay.db.execute('SELECT * FROM events WHERE scene=? AND version=?',
                                            (name, version)).fetchone()
            if rebuilt_row is None:
                compare(version, None, 'event.version', version)
            rebuilt = dict(rebuilt_row)
            for field in ('key', 'op', 'payload', 'digest'):
                compare(rebuilt[field], event[field], 'event.' + field, version)
            expected_entries = [dict(row) for row in replay.db.execute(
                'SELECT version,ordinal,body FROM entries WHERE scene=? AND version=? ORDER BY ordinal',
                (name, version))]
            actual_entries = entries_by_version.pop(version, [])
            for group in (expected_entries, actual_entries):
                for row in group:
                    row['body'] = decode(row['body'])
            compare(expected_entries, actual_entries, 'entries', version)
            compare(decode(rebuilt['receipt']), decode(event['receipt']), 'receipt', version)
        compare({}, entries_by_version, 'entries', source['version'])
        compare(dict(replay.current(name)), source, 'scene', source['version'])
        compare(replay.entities(name), entities, 'entities', source['version'])
    return response(name, source['version'], source['tick'], {'verified_events': len(events),
                                                             'verified_entries': len(entries)})


def decode(text):
    try:
        return json.loads(text)
    except ValueError:
        return text
