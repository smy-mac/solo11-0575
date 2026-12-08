"""Recovery box course item for the offline joint bench.

The instructor stores one cell of gas discharged by the brake cylinder during
relief, so it can be used once more to make up the main pipe.  A cell consumes
its one re-supply opportunity only when it moves from the recovery box ``R``
into the main pipe ``P0``.  From then on the ``used`` history travels with the
cell through edges, auxiliaries and cylinders; a used cell discharged again can
only go to the exhaust sink ``V``.

The label ledger (:mod:`rail_air_brake.ledger`) keeps the original source-tag
accounting, where every movement is aggregated as ``{label: amount}``.  This
module keeps the parallel reuse-history dimension::

    marks[container][label] = {'fresh': n, 'used': n}

``fresh`` means the cell has never consumed its re-supply opportunity (this
includes cells currently sitting in the recovery box, already recovered but not
yet re-supplied); ``used`` means it has been re-supplied exactly once.

Token drawing follows the original label order (``Ledger.labels``); within one
source label, already re-supplied cells are drawn before never-re-supplied
cells.  Aggregated label lots therefore stay identical to the legacy ledger
selection while the mark layer separates the two histories.
"""

import json
from copy import deepcopy

from .input import Error
from .ledger import require

#: Ledger container name of the recovery box.
BOX = 'R'
#: Entity table and row id used by :class:`rail_air_brake.store.Store`.
TABLE = 'recovery'
ROW = 'box'

FRESH = 'fresh'
USED = 'used'

# Routing outcomes recorded on cylinder exhaust entries.
OUT_RECOVERED = 'RECOVERED'                  # fresh cell captured into the box
OUT_ALREADY_RESUPPLIED = 'ALREADY_RESUPPLIED'  # used cell -> exhaust sink
OUT_BOX_FULL = 'BOX_FULL'                    # fresh cell, box at capacity -> V

MODE_AUTO = 'auto'
MODE_ORIGINAL = 'original'
MODE_SPLIT = 'split'

BASIS_RECOVERY_FIRST = 'RECOVERY_FIRST'
BASIS_ORIGINAL_ONLY = 'ORIGINAL_ONLY'
BASIS_SPECIFIED_SPLIT = 'SPECIFIED_SPLIT'


def invalid(field, **details):
    raise Error('INVALID_INPUT', field=field, **details)


def parse_directive(event):
    """Normalize the optional head-intake directive of a joint ``step``.

    Returns ``None`` when the event carries no recovery intake directive (the
    ordinary report tick, which still uses the deterministic two-box rule on
    recovery-enabled scenes).

    Canonical form::

        {"intake": {"mode": "auto"}}
        {"intake": {"mode": "original"}}
        {"intake": {"mode": "split", "supply": 1, "recovery": 1}}

    A few flat aliases are accepted as well so the course item can be driven
    from either the documented JSON or compact event files.
    """
    raw = event.get('intake')
    if raw is None:
        recovery_raw = event.get('recovery')
        if isinstance(recovery_raw, (dict, str)):
            return parse_directive({'intake': recovery_raw})
        if type(recovery_raw) is int and not isinstance(recovery_raw, bool) and recovery_raw > 0:
            # Compact encoding: "draw this many U from the recovery box"; the
            # target-difference equality is enforced by plan_head.
            return parse_split({'supply': 0, 'recovery': recovery_raw})
        if event.get('only_original') or event.get('original_only') or event.get('supply_only'):
            return {'mode': MODE_ORIGINAL}
        split = event.get('split')
        if isinstance(split, dict):
            return parse_split(split)
        if any(key in event for key in ('supply_in', 'recovery_in', 'from_supply', 'from_recovery')):
            return parse_split({
                'supply': event.get('supply_in', event.get('from_supply', 0)),
                'recovery': event.get('recovery_in', event.get('from_recovery', 0))})
        mode = event.get('intake_mode') or event.get('recovery_mode') or event.get('control')
        if isinstance(mode, str):
            return parse_mode_string(mode)
        if event.get('use_recovery') is False:
            return {'mode': MODE_ORIGINAL}
        source = event.get('source')
        if isinstance(source, str) and source in ('original', 'supply', 'recovery', 'auto'):
            return parse_mode_string(source)
        return None
    if isinstance(raw, str):
        return parse_mode_string(raw)
    if type(raw) is not dict:
        invalid('intake')
    mode = raw.get('mode')
    if mode is None:
        if isinstance(raw.get('split'), dict):
            return parse_split(raw['split'])
        if any(key in raw for key in ('supply', 'recovery', 'from_supply',
                                      'from_recovery', 'S', 'R')):
            return parse_split(raw)
        if raw.get('only_original') or raw.get('original_only') or raw.get('supply_only'):
            return {'mode': MODE_ORIGINAL}
        return {'mode': MODE_AUTO}
    if isinstance(mode, str):
        return parse_mode_string(mode, split_obj=raw)
    invalid('intake.mode')


def parse_mode_string(mode, split_obj=None):
    normalized = mode.strip().lower()
    if normalized == MODE_AUTO:
        return {'mode': MODE_AUTO}
    if normalized in (MODE_ORIGINAL, 'supply', 'source', 'original_only'):
        return {'mode': MODE_ORIGINAL}
    if normalized in (MODE_SPLIT, 'specified', 'manual'):
        return parse_split(split_obj or {})
    if normalized == 'recovery':
        # A recovery-only directive is equivalent to a split with supply 0.
        return parse_split({'supply': 0, 'recovery': 1})
    invalid('intake.mode')


def parse_split(obj):
    if type(obj) is not dict:
        invalid('intake.split')

    def pick(*names):
        for name in names:
            if name in obj:
                return obj[name]
        return 0

    supply = pick('supply', 'from_supply', 'S', 'original', 'supply_units')
    recovery = pick('recovery', 'from_recovery', 'R', 'box', 'recovery_units')
    for value, field in ((supply, 'intake.split.supply'), (recovery, 'intake.split.recovery')):
        if type(value) is not int or isinstance(value, bool) or value < 0:
            invalid(field)
    return {'mode': MODE_SPLIT, 'supply': supply, 'recovery': recovery}


def validate_capacity(capacity):
    if type(capacity) is not int or isinstance(capacity, bool) or not 1 <= capacity <= 8:
        invalid('recovery.capacity')
    return capacity


def box_from_data(data):
    """Load the :class:`RecoveryBox` persisted in ``data`` or ``None``."""
    row = (data.get(TABLE) or {}).get(ROW)
    if row is None:
        return None
    if isinstance(row, str):
        row = json.loads(row)
    if type(row) is not dict or 'capacity' not in row:
        raise Error('INVARIANT', field='recovery.state')
    return RecoveryBox(row['capacity'], row.get('marks'))


class RecoveryBox:
    """The recovery box plus the per-cell reuse history of every container."""

    def __init__(self, capacity, marks=None):
        self.capacity = validate_capacity(capacity)
        self.marks = marks if marks is not None else {}
        self.head_plan = None
        self.cylinder_reports = []
        self.flow_events = []

    # ---- persistence -------------------------------------------------
    @classmethod
    def initial(cls, capacity, balances):
        """Build a fresh box: every initial gas cell is ``fresh``."""
        cap = validate_capacity(capacity)
        marks = {}
        for container, lots in balances.items():
            entry = {}
            for label, amount in lots.items():
                if amount:
                    entry[label] = {FRESH: amount}
            if entry:
                marks[container] = entry
        return cls(cap, marks)

    def serialize(self):
        # Drop zero counts and emptied containers so persisted history only
        # carries positive, reconcilable splits.
        clean = {}
        for container, labels in self.marks.items():
            entry = {}
            for label, cell in labels.items():
                parts = {key: count for key, count in cell.items() if count > 0}
                if parts:
                    entry[label] = parts
            if entry:
                clean[container] = entry
        return {'capacity': self.capacity, 'marks': clean}

    # ---- derived views ------------------------------------------------
    @property
    def stored(self):
        """Total U currently in the recovery box."""
        return sum(cell.get(FRESH, 0) + cell.get(USED, 0)
                   for cell in self.marks.get(BOX, {}).values())

    @property
    def remaining(self):
        return self.capacity - self.stored

    def box_lots(self):
        """Label-aggregated lots of the box for the label ledger."""
        return {label: cell.get(FRESH, 0) + cell.get(USED, 0)
                for label, cell in self.marks.get(BOX, {}).items()
                if cell.get(FRESH, 0) + cell.get(USED, 0) > 0}

    def history(self, container):
        """Public split ``{label: {'fresh': n, 'used': n}}`` for a container."""
        return deepcopy(self.marks.get(container, {}))

    def all_history(self):
        """Full per-container, per-label fresh/used split for receipts."""
        return deepcopy(self.marks)

    def report(self):
        return {
            'enabled': True,
            'capacity': self.capacity,
            'box': {'amount': self.stored, 'remaining': self.remaining,
                    'labels': self.box_lots(), 'history': self.history(BOX)},
            'marks': self.all_history(),
            'head': self.head_plan,
            'cylinders': self.cylinder_reports,
            'flows': self.flow_events,
        }

    # ---- token selection ---------------------------------------------
    def draw(self, source, amount, labels):
        """Select ``amount`` cells from ``source`` in drawing order.

        Returns a list of ``{'label', 'used', 'amount'}`` plan pieces.  The
        label-level aggregation matches :meth:`Ledger.take`; inside a label the
        used cells come first.  Does not mutate state.
        """
        require(type(amount) is int and amount >= 0, container=source, phase='recovery.draw')
        plan = []
        remaining = amount
        table = self.marks.setdefault(source, {})
        for label in labels:
            if remaining == 0:
                break
            cell = table.get(label)
            if not cell:
                continue
            for used in (True, False):
                key = USED if used else FRESH
                available = cell.get(key, 0)
                if available <= 0:
                    continue
                taken = min(remaining, available)
                if taken:
                    plan.append({'label': label, 'used': used, 'amount': taken})
                    remaining -= taken
                if remaining == 0:
                    break
        require(remaining == 0, container=source, phase='recovery.draw',
                amount=amount, missing=remaining)
        return plan

    def _remove(self, source, plan):
        for piece in plan:
            cell = self.marks[source][piece['label']]
            key = USED if piece['used'] else FRESH
            cell[key] = cell.get(key, 0) - piece['amount']
            require(cell[key] >= 0, container=source, label=piece['label'])
            if cell[key] == 0:
                del cell[key]
            if not cell:
                del self.marks[source][piece['label']]

    def _add(self, dest, plan, promote_used=False):
        table = self.marks.setdefault(dest, {})
        for piece in plan:
            cell = table.setdefault(piece['label'], {})
            key = USED if (promote_used or piece['used']) else FRESH
            cell[key] = cell.get(key, 0) + piece['amount']

    def assert_matches(self, ledger):
        """The mark dimension must agree with every label-ledger container."""
        for container, lots in ledger.balances.items():
            marked = {}
            for label, cell in self.marks.get(container, {}).items():
                total = cell.get(FRESH, 0) + cell.get(USED, 0)
                if total:
                    marked[label] = total
            require(marked == dict(lots), container=container,
                    marked=marked, ledger=dict(lots), phase='recovery.consistency')
        require(self.stored <= self.capacity, container=BOX, phase='recovery.capacity')

    # ---- ledger-integrated movements ---------------------------------
    def transfer(self, ledger, domain, phase, source, dest, amount, reason, **data):
        """Move ``amount`` U with full history tracking (single destination)."""
        plan = self.draw(source, amount, ledger.labels)
        lots = ledger.take(source, amount)
        self._remove(source, plan)
        ledger.put(dest, lots)
        self._add(dest, plan)
        entry = ledger.movement(domain, phase, source, dest, lots, reason, **data)
        self.flow_events.append(dict(kind='move', domain=domain, phase=phase,
                                    source=source, destination=dest, amount=amount,
                                    lots=lots, plan=plan, entry=entry))
        return entry

    def take_plan(self, ledger, source, amount):
        """Take cells out of a source (deferred deposit, like pipe edges)."""
        plan = self.draw(source, amount, ledger.labels)
        lots = ledger.take(source, amount)
        self._remove(source, plan)
        return lots, plan

    def deposit_plan(self, dest, plan, promote_used=False):
        self._add(dest, plan, promote_used=promote_used)

    def resupply(self, ledger, amount, detail):
        """Move recovered gas ``R -> P0`` and spend its one re-supply chance."""
        if amount <= 0:
            return None
        plan = self.draw(BOX, amount, ledger.labels)
        lots = ledger.take(BOX, amount)
        self._remove(BOX, plan)
        ledger.put('P0', lots)
        # The re-supply event promotes every moved cell to ``used``.
        self._add('P0', plan, promote_used=True)
        entry = ledger.movement('pipe', 'head', BOX, 'P0', lots, 'REGULATE_IN',
                                recovery=dict(role='resupply', **detail))
        ledger.record('recovery', 'resupply', amount=amount, plan=plan, box_after=self.stored)
        self.flow_events.append(dict(kind='resupply', source=BOX, destination='P0',
                                    amount=amount, lots=lots, plan=plan, entry=entry))
        return entry

    # ---- head intake planning ----------------------------------------
    def plan_head(self, ledger, target, directive):
        """Decide the tick's first phase (head makeup) before any movement."""
        p0_before = ledger.amount('P0')
        delta = None if target is None else target - p0_before
        plan = {
            'target': target, 'p0_before': p0_before, 'delta': delta,
            'requested': 0 if delta is None or delta <= 0 else min(4, delta),
            'vented': 0, 'mode': None, 'basis': None,
            'from_supply': 0, 'from_recovery': 0, 'injected': 0, 'reasons': [],
            'supply_stock_before': ledger.amount('S'), 'box_stock_before': self.stored,
            'residual': None,
        }
        if directive is not None and directive['mode'] == MODE_SPLIT \
                and (delta is None or delta < 0):
            raise Error('INVALID_INPUT', field='intake.split',
                        reason='SPLIT_REQUIRES_CHARGE_TARGET', target=target,
                        p0_before=p0_before)
        if delta is None:
            self.head_plan = plan
            return plan
        if delta < 0:
            plan['vented'] = min(4, -delta)
            plan['mode'] = 'vent'
            plan['basis'] = 'TARGET_DOWN'
            plan['residual'] = delta + plan['vented']
            if abs(delta) > 4:
                plan['reasons'].append('RATE_LIMIT')
            self.head_plan = plan
            return plan

        need = min(4, delta)
        supply_stock = ledger.amount('S')
        box_stock = self.stored
        mode = directive['mode'] if directive else MODE_AUTO
        plan['mode'] = mode

        if mode == MODE_ORIGINAL:
            q_recovery = 0
            q_supply = min(need, supply_stock)
            plan['basis'] = BASIS_ORIGINAL_ONLY
            if q_supply < need:
                plan['reasons'].append('SOURCE_SHORT')
        elif mode == MODE_SPLIT:
            q_supply = directive['supply']
            q_recovery = directive['recovery']
            if q_supply + q_recovery != need:
                raise Error('INVALID_INPUT', field='intake.split',
                            reason='SPLIT_NOT_FULFILLED', need=need,
                            specified=q_supply + q_recovery, delta=delta,
                            rate_cap=4)
            if q_supply > supply_stock:
                raise Error('INVALID_INPUT', field='intake.split.supply',
                            reason='SUPPLY_STOCK_SHORT', requested=q_supply,
                            available=supply_stock)
            if q_recovery > box_stock:
                raise Error('INVALID_INPUT', field='intake.split.recovery',
                            reason='RECOVERY_STOCK_SHORT', requested=q_recovery,
                            available=box_stock)
            plan['basis'] = BASIS_SPECIFIED_SPLIT
        else:  # MODE_AUTO: deterministic recovery-first rule
            q_recovery = min(need, box_stock)
            q_supply = min(need - q_recovery, supply_stock)
            plan['basis'] = BASIS_RECOVERY_FIRST
            if q_supply + q_recovery < need:
                plan['reasons'].append('SOURCE_SHORT')

        if abs(delta) > 4:
            plan['reasons'].append('RATE_LIMIT')
        plan['from_supply'] = q_supply
        plan['from_recovery'] = q_recovery
        plan['injected'] = q_supply + q_recovery
        plan['supply_stock_before'] = supply_stock
        plan['box_stock_before'] = box_stock
        plan['residual'] = delta - plan['injected']
        self.head_plan = plan
        return plan

    # ---- cylinder exhaust routing ------------------------------------
    def route_exhaust(self, ledger, container, amount, index, requested, blocked, reasons):
        """Route the adjudicated cylinder discharge cell(s).

        The cylinder module has already decided ``amount`` (0 or 1 in the
        current model); only this cylinder exhaust may feed the box.  Cells are
        received in actual discharge order.  Returns ``(primary_entry, report)``.
        """
        box_before = self.stored
        plan = self.draw(container, amount, ledger.labels)
        routes = []
        groups = {}
        accepted_in_call = 0
        for piece in plan:
            if piece['used']:
                dest, outcome = 'V', OUT_ALREADY_RESUPPLIED
            elif self.stored + accepted_in_call >= self.capacity:
                dest, outcome = 'V', OUT_BOX_FULL
            else:
                dest, outcome = BOX, OUT_RECOVERED
                accepted_in_call += piece['amount']
            route = dict(label=piece['label'], reused=piece['used'],
                         amount=piece['amount'], destination=dest, outcome=outcome)
            routes.append(route)
            groups.setdefault(dest, []).append((piece, outcome, route))

        entries = []
        recovered = discarded = 0
        for dest, items in groups.items():
            lots = {}
            pieces = []
            outcomes = []
            for piece, outcome, route in items:
                lots[piece['label']] = lots.get(piece['label'], 0) + piece['amount']
                pieces.append(piece)
                outcomes.append(outcome)
                if dest == BOX:
                    recovered += piece['amount']
                else:
                    discarded += piece['amount']
            primary_outcome = outcomes[0] if len(outcomes) == 1 else ','.join(outcomes)
            entry = ledger.move_lots(
                'cylinder', 'exhaust', container, dest, lots, 'EXHAUST',
                index=index, requested=requested, blocked=blocked, reasons=reasons,
                recovery=dict(outcome=primary_outcome, routes=routes))
            self._remove(container, pieces)
            self._add(dest, pieces)
            entries.append(entry)
            kind = 'capture' if dest == BOX else 'discard'
            ledger.record('recovery', kind, index=index, amount=sum(lots.values()),
                          destination=dest, outcomes=outcomes)
            self.flow_events.append(dict(kind=kind, index=index, destination=dest,
                                         amount=sum(lots.values()), lots=lots,
                                         routes=routes, entry=entry))

        report = dict(index=index, discharged=amount, recovered=recovered,
                      discarded=discarded, capacity=self.capacity,
                      box_before=box_before, box_after=self.stored, routes=routes,
                      entries=entries)
        self.cylinder_reports.append(report)
        return (entries[0] if entries else None), report


#: Short alias for callers that think of the engine as the recovery subsystem.
Recovery = RecoveryBox
