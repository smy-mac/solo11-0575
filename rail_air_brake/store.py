import hashlib
import json
import sqlite3
from contextlib import contextmanager

from . import scene
from .input import Error, MODES, canonical, envelope, event_fields, identifier, seed


SCHEMA = '''
CREATE TABLE IF NOT EXISTS metadata (version INTEGER PRIMARY KEY CHECK(version=1));
INSERT OR IGNORE INTO metadata VALUES(1);
CREATE TABLE IF NOT EXISTS scenes (
 id TEXT PRIMARY KEY, seed TEXT NOT NULL, mode TEXT NOT NULL, rule INTEGER NOT NULL,
 count INTEGER NOT NULL, version INTEGER NOT NULL, tick INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS events (
 scene TEXT REFERENCES scenes(id), version INTEGER, key TEXT NOT NULL, op TEXT NOT NULL,
 payload TEXT NOT NULL, digest TEXT NOT NULL, receipt TEXT NOT NULL,
 PRIMARY KEY(scene,version), UNIQUE(scene,key));
CREATE TABLE IF NOT EXISTS entries (
 scene TEXT, version INTEGER, ordinal INTEGER, body TEXT NOT NULL,
 PRIMARY KEY(scene,version,ordinal), FOREIGN KEY(scene,version) REFERENCES events(scene,version));
'''


class Store:
    def __init__(self, path, readonly=False):
        from pathlib import Path
        target = Path(path).resolve().as_uri() + '?mode=ro' if readonly else path
        self.db = sqlite3.connect(target, uri=readonly, timeout=2, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA busy_timeout=2000')

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def initialize(self):
        self.db.execute('PRAGMA journal_mode=WAL')
        tables = '\n'.join(f'''CREATE TABLE IF NOT EXISTS {table} (
            scene TEXT REFERENCES scenes(id), id TEXT, body TEXT NOT NULL, PRIMARY KEY(scene,id));'''
                           for table in scene.ENTITIES)
        self.db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA + tables + '\nCOMMIT;')

    @contextmanager
    def transaction(self, write=False):
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def current(self, name):
        identifier(name, 'scene')
        row = self.db.execute('SELECT * FROM scenes WHERE id=?', (name,)).fetchone()
        if row is None:
            raise Error('NOT_FOUND', scene=name)
        return row

    def _tables(self):
        return {row[0] for row in self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}

    def entities(self, name, decode=json.loads):
        existing = self._tables()
        return {table: ({row['id']: decode(row['body']) for row in self.db.execute(
                    f'SELECT id,body FROM {table} WHERE scene=? ORDER BY id', (name,))}
                if table in existing else {})
                for table in scene.ENTITIES}

    def save(self, name, data):
        existing = self._tables()
        for table, rows in data.items():
            if table not in existing or not rows:
                continue
            self.db.executemany(f'''INSERT INTO {table} VALUES (?,?,?)
                ON CONFLICT(scene,id) DO UPDATE SET body=excluded.body''',
                                [(name, key, canonical(value)) for key, value in rows.items()])

    def create(self, document):
        cars = seed(document)
        name = document['scene']
        with self.transaction(write=True):
            row = self.db.execute('SELECT * FROM scenes WHERE id=?', (name,)).fetchone()
            if row:
                if row['seed'] != canonical(document):
                    raise Error('SEED_CONFLICT', scene=name, version=row['version'])
                return response(name, row['version'], row['tick'], {'mode': row['mode']})
            self.db.execute('INSERT INTO scenes VALUES (?,?,?,?,?,0,0)',
                            (name, canonical(document), document['mode'], 1, len(cars)))
            self.save(name, scene.initial(document, cars))
            return response(name, 0, 0, {'mode': document['mode']})

    def submit(self, op, event, before_commit=None):
        envelope(event)
        name, key = event['scene'], event['key']
        current_version = None
        try:
            with self.transaction(write=True):
                row = self.current(name)
                current_version = row['version']
                payload = canonical(event)
                digest = hashlib.sha256(canonical([op, event]).encode()).hexdigest()
                prior = self.db.execute('SELECT * FROM events WHERE scene=? AND key=?', (name, key)).fetchone()
                if prior:
                    if (digest, op, payload) != (prior['digest'], prior['op'], prior['payload']):
                        raise Error('EVENT_CONFLICT')
                    return json.loads(prior['receipt'])
                if row['rule'] != 1:
                    raise Error('UNSUPPORTED_VERSION')
                if row['mode'] not in MODES.get(op, ()):
                    raise Error('MODE_MISMATCH')
                event_fields(op, event, row['count'])
                if current_version >= 512:
                    raise Error('LIMIT')
                if event['expected_version'] != current_version:
                    raise Error('STALE_VERSION')
                if event['expected_tick'] != row['tick']:
                    raise Error('STALE_TICK', tick=row['tick'])
                version = current_version + 1
                tick = row['tick'] + op.endswith('step')
                data = self.entities(name)
                result = scene.advance(row['mode'], row['count'], data, op, event, version)
                reply = response(name, version, tick, result)
                self.save(name, data)
                self.db.execute('UPDATE scenes SET version=?, tick=? WHERE id=?', (version, tick, name))
                self.db.execute('INSERT INTO events VALUES(?,?,?,?,?,?,?)',
                                (name, version, key, op, payload, digest, canonical(reply)))
                self.db.executemany('INSERT INTO entries VALUES(?,?,?,?)',
                                    [(name, version, i, canonical(entry)) for i, entry in enumerate(result['entries'])])
                if before_commit:
                    before_commit()
                return reply
        except Error as exc:
            exc.details.setdefault('scene', name)
            if current_version is not None:
                exc.details.setdefault('version', current_version)
            raise
        except Exception as exc:
            raise transaction_error(exc, name, current_version) from exc

    def entries(self, name):
        return [dict(version=row['version'], ordinal=row['ordinal'], **json.loads(row['body']))
                for row in self.db.execute('SELECT * FROM entries WHERE scene=? ORDER BY version,ordinal', (name,))]

    def show(self, name):
        with self.transaction():
            row = self.current(name)
            data = self.entities(name)
            return response(name, row['version'], row['tick'],
                            dict(mode=row['mode'], rule_version=row['rule'], seed=json.loads(row['seed']),
                                 entities={key: value for key, value in data.items() if value}, entries=self.entries(name)))


def transaction_error(exc, name=None, version=None):
    sqlite_code = getattr(exc, 'sqlite_errorcode', 0)
    code = 'BUSY' if (sqlite_code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else 'TRANSACTION_FAILED'
    details = {k: v for k, v in [('scene', name), ('version', version)] if v is not None}
    return Error(code, **details)


def response(name, version, tick, result):
    return dict(ok=True, scene=name, version=version, tick=tick, result=result)
