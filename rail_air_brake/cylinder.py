def mechanics(amount, gap):
    travel = min(4, amount)
    return dict(X=travel, G=gap, F=2 * max(0, travel - gap),
                mode='IDLE' if travel == 0 else 'TAKEUP' if travel <= gap else 'CLAMP',
                saturated=travel == 4)


def execute(ledger, index, blocked, release, rig=None, feed_entry=None, rec=None):
    c = f'C{index}'
    before = ledger.amount(c)
    # cylinder.py adjudicates the actual discharged amount: at most one cell
    # per relief tick, and only above the residual floor.
    vented = min(1, max(0, before - 1)) if release and not blocked else 0
    reasons = []
    if release and blocked:
        reasons.append('EXHAUST_BLOCKED')
    if release and before <= 1:
        reasons.append('RESIDUAL_FLOOR')
    recovery_info = None
    if rec is not None and vented > 0:
        # Only this cylinder exhaust may enter the recovery box.  The router
        # receives cells in discharge order and sends used/box-full cells to V.
        exhaust, recovery_info = rec.route_exhaust(
            ledger, c, vented, index=index, requested=release, blocked=blocked,
            reasons=reasons)
    else:
        exhaust = ledger.move('cylinder', 'exhaust', c, 'V', vented, 'EXHAUST',
                              index=index, requested=release, blocked=blocked, reasons=reasons)
    result = dict(index=index, C=ledger.amount(c), sources=dict(ledger.balances[c]),
                  vented=vented, release=release, blocked=blocked, reasons=reasons,
                  feed_entry=feed_entry, exhaust_entry=exhaust)
    if recovery_info is not None:
        result['recovery'] = recovery_info
    if rig is not None:
        rig.update(mechanics(result['C'], rig['G']))
        result.update(rig)
        ledger.record('cylinder', 'force', **result)
    return result
