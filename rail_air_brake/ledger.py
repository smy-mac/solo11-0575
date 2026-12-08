from collections import Counter
from copy import deepcopy

from .input import Error


def require(condition, **details):
    if not condition:
        raise Error('INVARIANT', **details)


class Ledger:
    def __init__(self, balances, labels):
        self.balances = balances
        self.labels = labels
        self.opening = deepcopy(balances)
        self.records = []
        self.checked = 0

    def amount(self, container):
        return sum(self.balances[container].values())

    def record(self, domain, phase, **data):
        index = len(self.records)
        self.records.append(dict(domain=domain, phase=phase, **data))
        return index

    def take(self, source, quantity):
        require(0 <= quantity <= self.amount(source), container=source)
        stock = self.balances[source]
        lots = {}
        for label in self.labels:
            amount = min(quantity, stock.get(label, 0))
            if amount:
                lots[label] = amount
                stock[label] -= amount
                if stock[label] == 0:
                    del stock[label]
                quantity -= amount
        require(quantity == 0, container=source)
        return lots

    def put(self, dest, lots):
        stock = self.balances[dest]
        for label, amount in lots.items():
            stock[label] = stock.get(label, 0) + amount

    def movement(self, domain, phase, source, dest, lots, reason, **data):
        return self.record(domain, phase, source=source, destination=dest, lots=lots,
                           amount=sum(lots.values()), reason=reason, **data)

    def move(self, domain, phase, source, dest, amount, reason, **data):
        lots = self.take(source, amount)
        self.put(dest, lots)
        return self.movement(domain, phase, source, dest, lots, reason, **data)

    def move_lots(self, domain, phase, source, dest, lots, reason, **data):
        """Move a predetermined ``{label: amount}`` lot map exactly.

        Used by the recovery router, which decides per cell where the gas goes
        (recovery box vs exhaust sink) and therefore knows the exact lots.
        """
        stock = self.balances[source]
        for label, amount in lots.items():
            require(type(amount) is int and amount > 0 and stock.get(label, 0) >= amount,
                    container=source, label=label)
            stock[label] -= amount
            if stock[label] == 0:
                del stock[label]
        self.put(dest, lots)
        return self.movement(domain, phase, source, dest, lots, reason, **data)

    def inject(self, domain, dest, label, amount):
        self.labels.append(label)
        lots = {label: amount} if amount else {}
        self.put(dest, lots)
        return self.movement(domain, 'boundary', 'SYNTHETIC', dest, lots, 'SYNTHETIC_INPUT')

    def checkpoint(self):
        self.verify()
        self.opening = deepcopy(self.balances)
        self.checked = len(self.records)

    def verify(self):
        expected = {k: Counter(v) for k, v in self.opening.items()}
        for entry in self.records[self.checked:]:
            if 'lots' not in entry:
                continue
            src, dest, lots = entry['source'], entry['destination'], entry['lots']
            require(entry['amount'] == sum(lots.values()), phase=entry['phase'])
            for label, quantity in lots.items():
                require(label in self.labels and quantity > 0, phase=entry['phase'])
                if src != 'SYNTHETIC':
                    expected[src][label] -= quantity
                    require(expected[src][label] >= 0, container=src, phase=entry['phase'])
                expected[dest][label] += quantity
        for container, stock in self.balances.items():
            require(expected[container] == Counter(stock) and all(v > 0 for v in stock.values()),
                    container=container)
