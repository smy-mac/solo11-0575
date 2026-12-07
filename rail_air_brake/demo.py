from .audit import verify
from .input import Error
from .public import cases, check
from .store import Store, response


def interrupt():
    raise RuntimeError('public pre-commit interruption')


def run_demo(store):
    summaries = []
    db_path = store.db.execute('PRAGMA database_list').fetchone()['file']
    for fixture in cases():
        seed = fixture['seed']
        name = seed['scene']
        store.create(seed)
        rejected = 0
        for item in fixture['events']:
            op, event = item['op'], item['input']
            if 'error' in item:
                # A rejected event remains absent. On replay its original expected state
                # can already be in the past, so the audit checks the committed history.
                now = store.current(name)['version']
                if now == event['expected_version']:
                    try:
                        store.submit(op, event)
                    except Error as exc:
                        check(name, event['expected_tick'], {'error': item['error']}, {'error': exc.code})
                    else:
                        raise Error('INVARIANT', scene=name, field='expected_rejection')
                else:
                    check(name, event['expected_tick'], {'key': None}, {'key': store.db.execute(
                        'SELECT key FROM events WHERE scene=? AND key=?', (name, event['key'])).fetchone()})
                rejected += 1
                continue
            if item.get('interrupt') and store.current(name)['version'] == event['expected_version']:
                before = store.show(name)
                try:
                    store.submit(op, event, before_commit=interrupt)
                except Error as exc:
                    check(name, before['tick'], {'error': 'TRANSACTION_FAILED'}, {'error': exc.code})
                else:
                    raise Error('INVARIANT', scene=name, field='expected_interruption')
                with Store(db_path, readonly=True) as reopened:
                    check(name, before['tick'], {'snapshot': before}, {'snapshot': reopened.show(name)})
            reply = store.submit(op, event)
            check(name, reply['tick'], item['checks'], reply['result'])
            check(name, reply['tick'], {'receipt': reply}, {'receipt': store.submit(op, event)})
        audited = verify(store, name)
        summaries.append(dict(scene=name, version=audited['version'], tick=audited['tick'], rejected=rejected,
                              **audited['result']))
    return response('demo', sum(row['version'] for row in summaries), sum(row['tick'] for row in summaries),
                    {'scenes': summaries})
