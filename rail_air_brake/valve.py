from .input import Error


def distribute(ledger, index, state, pressure, rec=None):
    p, a, c = (f'{kind}{index}' for kind in 'PAC')
    previous = state['latched']
    locked = previous or pressure <= 1
    aux, room = ledger.amount(a), 6 - ledger.amount(c)
    reasons = []
    if pressure >= 5:
        mode = 'PURGE' if locked else 'CHARGE'
        nominal = 0 if locked else 2
        amount = min(nominal, 8 - aux, pressure - 4)
        source, dest = p, a
        if mode == 'CHARGE':
            if aux == 8:
                reasons.append('AUX_FULL')
            if pressure - 4 < nominal:
                reasons.append('PRESSURE_RESERVE')
        else:
            reasons.append('AWAIT_RESET')
    else:
        mode = 'EMERGENCY' if locked else 'SERVICE' if pressure <= 3 else 'HOLD'
        nominal = {'EMERGENCY': 3, 'SERVICE': 2, 'HOLD': 0}[mode]
        amount = min(nominal, aux, room)
        source, dest = a, c
        if aux < nominal:
            reasons.append('AUX_SHORT')
        if room < nominal:
            reasons.append('CYL_CAPACITY')
    state.update(latched=locked, mode=mode, sample=pressure)
    result = dict(index=index, pressure=pressure, mode=mode, latched=locked,
                  latch='CONTINUED' if previous else 'NEW' if locked else 'CLEAR',
                  nominal=nominal, aux_before=aux, cylinder_room=room, actual=amount,
                  release=pressure >= 5, reasons=reasons)
    if rec is not None:
        result['entry'] = rec.transfer(ledger, 'valve', 'valve', source, dest, amount,
                                       mode, **result)
    else:
        result['entry'] = ledger.move('valve', 'valve', source, dest, amount, mode, **result)
    return result


def reset(ledger, index, state):
    pressure, cylinder = ledger.amount(f'P{index}'), ledger.amount(f'C{index}')
    unmet = []
    if not state['latched']:
        unmet.append('NOT_LATCHED')
    if pressure < 5:
        unmet.append('PRESSURE_LOW')
    if cylinder > 1:
        unmet.append('CYL_PRESSURIZED')
    if unmet:
        raise Error('RESET_BLOCKED', unmet=unmet, pressure=pressure, cylinder=cylinder)
    state['latched'] = False
    result = dict(index=index, pressure=pressure, cylinder=cylinder, latched=False)
    ledger.record('valve', 'reset', **result)
    return result
