from .ledger import require


def propagate(ledger, nodes, edges, target, rec=None, directive=None):
    if rec is None:
        return _propagate_legacy(ledger, nodes, edges, target)

    head_plan = rec.plan_head(ledger, target, directive)
    injected = head_plan['injected']
    vented = head_plan['vented']
    reasons = list(head_plan['reasons'])
    if head_plan['from_supply']:
        rec.transfer(ledger, 'pipe', 'head', 'S', 'P0', head_plan['from_supply'],
                     'REGULATE_IN')
    if head_plan['from_recovery']:
        rec.resupply(ledger, head_plan['from_recovery'],
                     dict(mode=head_plan['mode'], basis=head_plan['basis']))
    if vented:
        rec.transfer(ledger, 'pipe', 'head', 'P0', 'V', vented, 'REGULATE_OUT')
    head = dict(target=target, injected=injected, vented=vented, reasons=reasons,
                residual=(None if target is None
                          else head_plan['delta'] - injected + vented),
                intake={key: head_plan[key] for key in (
                    'mode', 'basis', 'from_supply', 'from_recovery', 'requested',
                    'p0_before', 'delta', 'supply_stock_before', 'box_stock_before')})
    ledger.record('pipe', 'head', **head)
    ledger.checkpoint()
    frozen = [ledger.amount(f'P{i}') for i in range(len(nodes))]
    wave, incoming = [], []
    for i, edge in enumerate(edges):
        dp = frozen[i] - frozen[i + 1]
        amount = min(2, abs(dp) // 2) if edge['open'] else 0
        q = amount if dp >= 0 else -amount
        reason = ('ISOLATED' if not edge['open'] else 'FLOW' if amount else
                  'HALF_TRUNCATED' if dp else 'BALANCED')
        result = dict(index=i, difference=dp, open=edge['open'], flow=q, reason=reason)
        wave.append(result)
        if amount:
            source, dest = (f'P{i}', f'P{i+1}') if q > 0 else (f'P{i+1}', f'P{i}')
            lots, plan = rec.take_plan(ledger, source, amount)
            incoming.append((dest, lots, plan))
            ledger.movement('pipe', 'edge', source, dest, lots, **result)
        else:
            ledger.record('pipe', 'edge', **result)
    for dest, lots, plan in incoming:
        ledger.put(dest, lots)
        rec.deposit_plan(dest, plan)
    ledger.checkpoint()
    flows = [0, *(edge['flow'] for edge in wave), 0]
    leaks = []
    for i, node in enumerate(nodes):
        p = f'P{i}'
        available = ledger.amount(p)
        require(available == frozen[i] + flows[i] - flows[i+1], container=p)
        rate = node['rate']
        actual = min(available, rate)
        rec.transfer(ledger, 'pipe', 'leak', p, 'V', actual, 'LEAK', index=i, rate=rate,
                     limited=rate > available)
        node['sample'] = ledger.amount(p)
        leaks.append(dict(index=i, rate=rate, amount=actual, sample=node['sample'],
                          limited=rate > available))
    ledger.checkpoint()
    return dict(head=head, edges=wave, leaks=leaks, samples=[n['sample'] for n in nodes])


def _propagate_legacy(ledger, nodes, edges, target):
    stock = ledger.amount('P0')
    supply = ledger.amount('S')
    delta = 0 if target is None else target - stock
    injected = min(4, max(0, delta), supply)
    vented = min(4, max(0, -delta))
    reasons = []
    if delta > supply and injected < delta:
        reasons.append('SOURCE_SHORT')
    if abs(delta) > 4:
        reasons.append('RATE_LIMIT')
    if injected:
        ledger.move('pipe', 'head', 'S', 'P0', injected, 'REGULATE_IN')
    if vented:
        ledger.move('pipe', 'head', 'P0', 'V', vented, 'REGULATE_OUT')
    head = dict(target=target, injected=injected, vented=vented, reasons=reasons,
                residual=None if target is None else delta - injected + vented)
    ledger.record('pipe', 'head', **head)
    ledger.checkpoint()
    frozen = [ledger.amount(f'P{i}') for i in range(len(nodes))]
    wave, incoming = [], []
    for i, edge in enumerate(edges):
        dp = frozen[i] - frozen[i + 1]
        amount = min(2, abs(dp) // 2) if edge['open'] else 0
        q = amount if dp >= 0 else -amount
        reason = ('ISOLATED' if not edge['open'] else 'FLOW' if amount else
                  'HALF_TRUNCATED' if dp else 'BALANCED')
        result = dict(index=i, difference=dp, open=edge['open'], flow=q, reason=reason)
        wave.append(result)
        if amount:
            source, dest = (f'P{i}', f'P{i+1}') if q > 0 else (f'P{i+1}', f'P{i}')
            lots = ledger.take(source, amount)
            incoming.append((dest, lots))
            ledger.movement('pipe', 'edge', source, dest, lots, **result)
        else:
            ledger.record('pipe', 'edge', **result)
    for dest, lots in incoming:
        ledger.put(dest, lots)
    ledger.checkpoint()
    flows = [0, *(edge['flow'] for edge in wave), 0]
    leaks = []
    for i, node in enumerate(nodes):
        p = f'P{i}'
        available = ledger.amount(p)
        require(available == frozen[i] + flows[i] - flows[i+1], container=p)
        rate = node['rate']
        actual = min(available, rate)
        ledger.move('pipe', 'leak', p, 'V', actual, 'LEAK', index=i, rate=rate,
                    limited=rate > available)
        node['sample'] = ledger.amount(p)
        leaks.append(dict(index=i, rate=rate, amount=actual, sample=node['sample'],
                          limited=rate > available))
    ledger.checkpoint()
    return dict(head=head, edges=wave, leaks=leaks, samples=[n['sample'] for n in nodes])
