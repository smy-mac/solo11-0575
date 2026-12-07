from pathlib import Path

from .input import Error, load


def cases():
    return load(Path(__file__).with_name('fixtures.json'))


def check(scene, tick, checks, result):
    for field, expected in checks.items():
        actual = result
        try:
            for part in field.split('.'):
                actual = actual[int(part)] if isinstance(actual, list) else actual[part]
        except (KeyError, IndexError, TypeError):
            actual = None
        if type(actual) is not type(expected) or actual != expected:
            raise Error('INVARIANT', scene=scene, tick=tick, field=field,
                        expected=expected, actual=actual)
