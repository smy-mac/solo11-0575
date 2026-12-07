from .ledger import require


def propagate(ledger, nodes, edges, target):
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
