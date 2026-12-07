"""Independent integer oracle. Gas is represented as individual labeled tokens."""
import json
from collections import Counter

from .input import Error
from .public import cases, check


class Tokens:
    def __init__(self, document):
        self.mode = document['mode']
        seed = document['seed']
        cars = seed.get('cars', [seed])
        self.gas = {'V': []}
        initial = {}
        if 'supply' in seed:
            initial['S'] = seed['supply']
        for code, field in zip('PAC', ('pipe', 'aux', 'cyl')):
            for i, car in enumerate(cars):
                if field in car:
                    initial[f'{code}{i}'] = car[field]
        self.order = list(initial)
        for container, amount in initial.items():
            self.gas[container] = [container] * amount
        self.initial = sum(initial.values())
        self.injected = 0
        self.count = len(cars)
        self.gaps = [car.get('gap') for car in cars]
        self.edges = [True] * (self.count - 1)
        self.rates = [0] * self.count
        self.blocks = [False] * self.count
        self.locks = [False] * self.count
        self.expected = Counter({k: v for k, v in initial.items() if v})

    def n(self, dest):
        return len(self.gas[dest])

    def remove(self, source, amount):
        self.gas[source].sort(key=self.order.index)
        result = self.gas[source][:amount]
        del self.gas[source][:amount]
        return result

    def move(self, source, dest, amount):
        self.gas[dest] += self.remove(source, amount)

    def inject(self, dest, label, amount):
        self.order.append(label)
        self.injected += amount
        self.expected[label] += amount
        self.gas[dest].extend([label] * amount)

    def apply(self, op, e):
        i = e.get('index', 0)
        if op == 'pipe set':
            if e['kind'] == 'edge':
                self.edges[i] = e['open']
            else:
                self.rates[i] = e['rate']
            return {}
        if op == 'cylinder set':
            self.blocks[i] = e['blocked']
            return {}
        if op == 'valve reset':
            if not self.locks[i] or self.n(f'P{i}') < 5 or self.n(f'C{i}') > 1:
                raise Error('RESET_BLOCKED')
            self.locks[i] = False
            return {'latched': False}
        output = {}
        label = f"B{e['expected_version']+1}"
        if self.mode in ('joint', 'pipe'):
            if e['target'] is not None:
                difference = e['target'] - self.n('P0')
                if difference > 0:
                    self.move('S', 'P0', min(difference, self.n('S'), 4))
                elif difference < 0:
                    self.move('P0', 'V', min(-difference, 4))
            pressures = [self.n(f'P{i}') for i in range(self.count)]
            edges, arrival = [], []
            for i, opened in enumerate(self.edges):
                delta = pressures[i] - pressures[i+1]
                magnitude = min(2, abs(delta) // 2) if opened else 0
                edges.append({'flow': magnitude if delta >= 0 else -magnitude})
                sender, receiver = (i, i+1) if delta >= 0 else (i+1, i)
                arrival.append((f'P{receiver}', self.remove(f'P{sender}', magnitude)))
            for dest, tokens in arrival:
                self.gas[dest].extend(tokens)
            for i, rate in enumerate(self.rates):
                self.move(f'P{i}', 'V', rate)
            output['pipe'] = {'edges': edges}
        if self.mode == 'valve':
            self.gas.setdefault('RETURN', [])
            self.move('P0', 'RETURN', self.n('P0'))
            self.inject('P0', label, e['pipe'])
        if self.mode == 'cylinder':
            feed = min(e['feed'], 6-self.n('C0'))
            self.inject('C0', label, feed)
            output['feed'] = {'actual': feed}
        if self.mode != 'pipe':
            output['cylinders'] = []
            if self.mode != 'cylinder':
                output['valves'] = []
            for i in range(self.count):
                c, a, p = f'C{i}', f'A{i}', f'P{i}'
                if self.mode == 'cylinder':
                    release = e['release']
                else:
                    pressure = self.n(p)
                    if pressure <= 1:
                        self.locks[i] = True
                    release = pressure >= 5
                    actual, reasons = 0, []
                    if release:
                        mode = 'PURGE' if self.locks[i] else 'CHARGE'
                        if mode == 'CHARGE':
                            actual = min(2, 8-self.n(a), pressure-4)
                            self.move(p, a, actual)
                    elif self.locks[i] or pressure <= 3:
                        mode, quota = ('EMERGENCY', 3) if self.locks[i] else ('SERVICE', 2)
                        if self.n(a) < quota:
                            reasons.append('AUX_SHORT')
                        if 6-self.n(c) < quota:
                            reasons.append('CYL_CAPACITY')
                        actual = min(quota, self.n(a), 6-self.n(c))
                        self.move(a, c, actual)
                    else:
                        mode = 'HOLD'
                    output['valves'].append(dict(mode=mode, latched=self.locks[i], actual=actual, reasons=reasons))
                if release and not self.blocks[i] and self.n(c) > 1:
                    self.move(c, 'V', 1)
                gap = self.gaps[i]
                travel = min(4, self.n(c))
                if gap is not None:
                    output['cylinders'].append(dict(X=travel, F=2*max(0, travel-gap),
                                                    mode='IDLE' if travel == 0 else 'TAKEUP' if travel <= gap else 'CLAMP'))
        output['inventory'] = {k: len(v) for k, v in self.gas.items()}
        output['balances'] = {k: dict(Counter(v)) for k, v in self.gas.items()}
        total = sum(output['inventory'].values())
        check(e['scene'], e['expected_tick']+1, {'total': self.initial+self.injected,
              'labels': dict(+self.expected)}, {'total': total, 'labels': dict(Counter(
                  token for gas in self.gas.values() for token in gas))})
        output['accounting'] = {'total': total}
        return output


def verify_public():
    count = 0
    for fixture in cases():
        oracle = Tokens(fixture['seed'])
        for item in fixture['events']:
            event = item['input']
            tick = event['expected_tick'] + item['op'].endswith('step')
            try:
                result = oracle.apply(item['op'], event)
            except Error as error:
                if error.code != item.get('error'):
                    error.details.update(scene=event['scene'], tick=tick)
                    raise
            else:
                if 'error' in item:
                    raise Error('INVARIANT', scene=event['scene'], tick=tick, field='expected_rejection')
                check(event['scene'], tick, item['checks'], result)
            count += 1
    return count


def main():
    try:
        print(json.dumps({'ok': True, 'verified_operations': verify_public()}))
    except Error as error:
        print(json.dumps({'ok': False, 'error': error.code, **error.details}))
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
