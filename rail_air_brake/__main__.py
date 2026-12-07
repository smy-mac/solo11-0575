import argparse
import json
import sqlite3
import sys

from .audit import verify
from .input import Error, load
from .store import Store, transaction_error


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Error('INVALID_INPUT', message=message)


def parser():
    root = Parser(description='逐车余风 · 离线气动教学台')
    root.add_argument('--db', required=True)
    commands = root.add_subparsers(dest='command', required=True)
    commands.add_parser('init').add_argument('--seed')
    commands.add_parser('demo')
    commands.add_parser('step').add_argument('--input', required=True)
    for name in ('show', 'audit'):
        commands.add_parser(name).add_argument('--scene', required=True)
    for domain, actions in [('pipe', ('step', 'set')), ('valve', ('step', 'reset')),
                            ('cylinder', ('step', 'set'))]:
        group = commands.add_parser(domain).add_subparsers(dest='action', required=True)
        for action in actions:
            group.add_parser(action).add_argument('--input', required=True)
    return root


def run(args):
    with Store(args.db, readonly=args.command in ('show', 'audit')) as store:
        if args.command == 'init':
            doc = load(args.seed) if args.seed else None
            store.initialize()
            if args.seed:
                return store.create(doc)
            return dict(ok=True, scene=None, version=0, tick=0, result={'schema_version': 1})
        if args.command == 'demo':
            from .demo import run_demo
            store.initialize()
            return run_demo(store)
        if args.command == 'show':
            return store.show(args.scene)
        if args.command == 'audit':
            return verify(store, args.scene)
        op = ' '.join(filter(None, (args.command, getattr(args, 'action', None))))
        return store.submit(op, load(args.input))


def main(argv=None):
    try:
        result = run(parser().parse_args(argv))
    except (Error, sqlite3.Error) as exc:
        if not isinstance(exc, Error):
            exc = transaction_error(exc)
        print(json.dumps(dict(ok=False, error=exc.code, **exc.details), ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
