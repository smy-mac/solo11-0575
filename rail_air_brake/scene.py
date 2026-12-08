from collections import Counter

from . import cylinder, pipe, recovery, valve
from .input import Error
from .ledger import Ledger, require


ENTITIES = ('supply', 'nodes', 'edges', 'aux', 'valves', 'cylinders', 'rigs', 'vents',
            'sinks', 'labels', recovery.TABLE)


def initial(document, cars):
    data = {name: {} for name in ENTITIES}
    mode = document['mode']
    stock = {}
    if mode in ('joint', 'pipe'):
        stock['S'] = document['seed']['supply']
        data['supply']['S'] = {}
        data['edges'] = {str(i): dict(open=True) for i in range(len(cars) - 1)}
    for i, car in enumerate(cars):
        key = str(i)
        if 'pipe' in car:
            stock[f'P{i}'] = car['pipe']
            data['nodes'][key] = dict(rate=0, sample=car['pipe'])
        if 'aux' in car:
            stock[f'A{i}'] = car['aux']
            data['aux'][key] = {}
            data['valves'][key] = dict(latched=False, mode='UNSAMPLED', sample=None)
        if 'cyl' in car:
            stock[f'C{i}'] = car['cyl']
            data['cylinders'][key] = {}
            data['vents'][key] = dict(blocked=False)
        if 'gap' in car:
            data['rigs'][key] = cylinder.mechanics(car['cyl'], car['gap'])
    if mode == 'valve':
        data['sinks']['RETURN'] = {}
    locations = balances(data)
    for position, label in enumerate(sorted(stock, key=lambda name: ('SPAC'.index(name[0]), int(name[1:] or 0)))):
        quantity = stock[label]
        data['labels'][label] = dict(order=position, amount=quantity, synthetic=False)
        if quantity:
            locations[label][label] = quantity
    recovery_spec = document['seed'].get('recovery') if mode == 'joint' else None
    if recovery_spec is None and mode == 'joint' and 'recovery_capacity' in document['seed']:
        recovery_spec = {'capacity': document['seed']['recovery_capacity']}
    if recovery_spec is not None:
        box = recovery.RecoveryBox.initial(recovery_spec['capacity'], locations)
        data[recovery.TABLE] = {recovery.ROW: box.serialize()}
    return data


def balances(data):
    data['sinks'].setdefault('V', {})
    result = {**data['sinks'], **data['supply']}
    for table, prefix in [('nodes', 'P'), ('aux', 'A'), ('cylinders', 'C')]:
        for index, row in data[table].items():
            result[prefix + index] = row.setdefault('lots', {})
    return result


def ordered(rows):
    return [rows[key] for key in sorted(rows, key=int)]


def advance(mode, count, data, op, event, version):
    labels = data['labels']
    rec = recovery.box_from_data(data)
    directive = recovery.parse_directive(event) if op == 'step' else None
    if rec is None and directive is not None and directive['mode'] == recovery.MODE_SPLIT \
            and directive['recovery'] > 0:
        raise Error('INVALID_INPUT', field='intake.split.recovery',
                    reason='NO_RECOVERY_BOX')
    balance_map = balances(data)
    if rec is not None:
        # The box is a real ledger container; its label lots are mirrored from
        # the mark layer and kept in sync by recovery-aware movements.
        balance_map[recovery.BOX] = rec.box_lots()
    ledger = Ledger(balance_map, sorted(labels, key=lambda name: labels[name]['order']))
    result = {}
    index = str(event.get('index', 0))
    if op == 'pipe set':
        field, table = ('open', 'edges') if event['kind'] == 'edge' else ('rate', 'nodes')
        data[table][index][field] = event[field]
        result = dict(index=int(index), kind=event['kind'], **{field: event[field]})
        ledger.record('pipe', 'setting', **result)
    elif op == 'cylinder set':
        data['vents'][index]['blocked'] = event['blocked']
        result = dict(index=int(index), blocked=event['blocked'])
        ledger.record('cylinder', 'setting', **result)
    elif op == 'valve reset':
        result = valve.reset(ledger, int(index), data['valves'][index])
    else:
        label = f'B{version}'
        if mode in ('joint', 'pipe'):
            result['pipe'] = pipe.propagate(
                ledger, ordered(data['nodes']), ordered(data['edges']), event['target'],
                rec=rec if mode == 'joint' else None,
                directive=directive if mode == 'joint' else None)
        if mode == 'valve':
            ledger.move('valve', 'boundary', 'P0', 'RETURN', ledger.amount('P0'), 'SYNTHETIC_RETURN')
            ledger.inject('valve', 'P0', label, event['pipe'])
            data['nodes']['0']['sample'] = event['pipe']
            labels[label] = dict(order=len(labels), amount=event['pipe'], synthetic=True)
            ledger.checkpoint()
        if mode in ('joint', 'valve'):
            result['valves'] = [valve.distribute(ledger, i, data['valves'][str(i)],
                                               data['nodes'][str(i)]['sample'], rec=rec)
                                for i in range(count)]
            ledger.checkpoint()
        if mode == 'cylinder':
            amount = min(event['feed'], 6 - ledger.amount('C0'))
            entry = ledger.inject('cylinder', 'C0', label, amount)
            labels[label] = dict(order=len(labels), amount=amount, synthetic=True)
            result['feed'] = dict(requested=event['feed'], actual=amount, unfilled=event['feed']-amount,
                                  entry=entry, reasons=['CYL_CAPACITY'] if amount < event['feed'] else [])
            ledger.record('cylinder', 'feed', **result['feed'])
        if mode != 'pipe':
            result['cylinders'] = []
            for i in range(count):
                decision = result['valves'][i] if mode != 'cylinder' else event
                feed_entry = result['feed']['entry'] if mode == 'cylinder' else decision['entry']
                result['cylinders'].append(cylinder.execute(ledger, i, data['vents'][str(i)]['blocked'],
                                                          decision['release'], data['rigs'].get(str(i)),
                                                          feed_entry, rec=rec))
    ledger.verify()
    if rec is not None:
        rec.assert_matches(ledger)
    totals = Counter()
    for container, lots in ledger.balances.items():
        cap = {'P': 8, 'A': 8, 'C': 6, 'S': 64}.get(container[0])
        require(cap is None or sum(lots.values()) <= cap, container=container)
        totals.update(lots)
    initial_total = sum(row['amount'] for row in labels.values() if not row['synthetic'])
    injected = sum(row['amount'] for row in labels.values() if row['synthetic'])
    require(totals == Counter({label: row['amount'] for label, row in labels.items()}))
    require(sum(totals.values()) == initial_total + injected)
    if rec is not None:
        # Persist the reuse-history dimension; the label lots above are already
        # persisted through the regular entity tables.
        data[recovery.TABLE][recovery.ROW] = rec.serialize()
        result['recovery'] = rec.report()
    result.update(inventory={key: sum(value.values()) for key, value in ledger.balances.items()},
                  balances=ledger.balances,
                  accounting=dict(initial=initial_total, injected=injected, total=sum(totals.values()),
                                  labels=dict(totals)), entries=ledger.records)
    result['diagnostics'] = [dict(entry=i, reasons=reasons) for i, row in enumerate(ledger.records)
                             if (reasons := row.get('reasons') or
                                 ([row['reason']] if row.get('reason') == 'ISOLATED' else []) or
                                 (['LEAK_LIMIT'] if row.get('limited') else []) or
                                 (['LEAK'] if row['phase'] == 'leak' and row['amount'] else []))]
    return result
