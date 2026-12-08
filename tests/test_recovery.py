"""Course tests for the one-shot cylinder-exhaust recovery box.

Every scenario here is driven through the real SQLite-backed service
(``Store.submit`` / CLI) in a writable temporary directory; no bench hardware or
external services are involved.  The two long narratives from the task
specification are reproduced tick by tick, including the interrupt/reopen
behaviour and the audit replay.
"""
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from rail_air_brake.audit import verify
from rail_air_brake.input import Error
from rail_air_brake.recheck import verify_public
from rail_air_brake.recovery import RecoveryBox
from rail_air_brake.store import Store


ROOT = Path(__file__).resolve().parents[1]

#: Worked example 1: supply 1, main pipe 5, aux 0, cylinder 2, gap 0, box 2.
SEED_CHOICE = {'supply': 1,
               'cars': [{'pipe': 5, 'aux': 0, 'cyl': 2, 'gap': 0}],
               'recovery': {'capacity': 2}}

#: Worked example 2: supply 16, pipe/aux 0, cylinder 1, gap 0, box 2.
SEED_LONG = {'supply': 16,
             'cars': [{'pipe': 0, 'aux': 0, 'cyl': 1, 'gap': 0}],
             'recovery': {'capacity': 2}}


def interrupt():
    raise RuntimeError('public pre-commit interruption')


class RecoveryTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'recovery.sqlite'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.initialize()

    def create(self, name, seed):
        doc = dict(scene=name, mode='joint', rule_version=1, seed=seed)
        self.store.create(doc)
        return doc

    def event(self, name, key, **fields):
        row = self.store.current(name)
        return dict(scene=name, key=key, expected_version=row['version'],
                    expected_tick=row['tick'], **fields)

    def step(self, name, key, **fields):
        return self.store.submit('step', self.event(name, key, **fields))['result']

    def rejected(self, code, function, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            function(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception.details)
        return ctx.exception.details

    def marks(self, name):
        return self.store.entities(name)['recovery']['box']['marks']

    def entries(self, name):
        return self.store.show(name)['result']['entries']


class SeedAndCompatibility(RecoveryTestBase):
    def test_capacity_registration_bounds_and_shape(self):
        for capacity in (1, 2, 8):
            name = f'cap{capacity}'
            self.create(name, {'supply': 1, 'cars': [{'pipe': 0, 'aux': 0, 'cyl': 0, 'gap': 0}],
                              'recovery': {'capacity': capacity}})
            body = self.store.entities(name)['recovery']['box']
            self.assertEqual(body['capacity'], capacity)
            self.assertEqual(body['marks'].get('R', {}), {})
        for bad in (0, 9, -1, 1.5, '2', True):
            seed = {'supply': 1, 'cars': [{'pipe': 0, 'aux': 0, 'cyl': 0, 'gap': 0}],
                    'recovery': {'capacity': bad}}
            self.rejected('INVALID_INPUT', self.store.create,
                          dict(scene=f'bad{bad}', mode='joint', rule_version=1, seed=seed))
        for bad_recovery in ([1, 2], {'capacity': 2, 'extra': 1}, {}, 'two'):
            seed = {'supply': 1, 'cars': [{'pipe': 0, 'aux': 0, 'cyl': 0, 'gap': 0}],
                    'recovery': bad_recovery}
            self.rejected('INVALID_INPUT', self.store.create,
                          dict(scene=f'shape{type(bad_recovery).__name__}', mode='joint',
                               rule_version=1, seed=seed))

    def test_unregistered_scene_keeps_original_messages(self):
        self.create('plain', {'supply': 1, 'cars': [{'pipe': 5, 'aux': 0, 'cyl': 2, 'gap': 0}]})
        out = self.step('plain', 't1', target=None)
        self.assertNotIn('recovery', out)
        self.assertNotIn('intake', out['pipe']['head'])
        # The discharged cell goes straight to V exactly as before.
        exhaust = next(e for e in self.entries('plain')
                       if e['domain'] == 'cylinder' and e['phase'] == 'exhaust' and e['amount'])
        self.assertEqual((exhaust['source'], exhaust['destination'], exhaust['lots']),
                         ('C0', 'V', {'C0': 1}))
        shown = self.store.show('plain')['result']
        self.assertNotIn('recovery', shown['entities'])
        self.assertTrue(verify(self.store, 'plain')['ok'])

    def test_existing_database_without_recovery_table_opens(self):
        self.create('oldlib', {'supply': 2, 'cars': [{'pipe': 1, 'aux': 0, 'cyl': 1, 'gap': 0}]})
        self.step('oldlib', 't1', target=2)
        # Simulate a database written by the baseline release: no recovery table.
        self.store.db.execute('DROP TABLE recovery')
        with Store(self.path, readonly=True) as ro:
            shown = ro.show('oldlib')
            self.assertEqual(shown['version'], 1)
            self.assertEqual(verify(ro, 'oldlib')['ok'], True)
        with Store(self.path) as reopened:
            row = reopened.current('oldlib')
            event = dict(scene='oldlib', key='t2', expected_version=row['version'],
                         expected_tick=row['tick'], target=None)
            reply = reopened.submit('step', event)
            self.assertEqual(reply['version'], 2)
            self.assertTrue(verify(reopened, 'oldlib')['ok'])

    def test_seed_conflict_still_enforced_with_recovery(self):
        doc = self.create('dup', SEED_CHOICE)
        self.assertEqual(self.store.create(dict(doc))['version'], 0)
        changed = dict(doc, seed=dict(SEED_CHOICE, recovery={'capacity': 1}))
        details = self.rejected('SEED_CONFLICT', self.store.create, changed)
        self.assertEqual(details['version'], 0)


class ChoiceBetweenBooks(RecoveryTestBase):
    """Worked example 1: the two tick-2 splits booked into separate accounts."""

    def _first_tick(self, name):
        out = self.step(name, 't1', target=None)
        self.assertEqual(out['pipe']['head']['injected'], 0)
        valve = out['valves'][0]
        self.assertEqual((valve['mode'], valve['actual'], out['pipe']['samples'][0]),
                         ('CHARGE', 1, 5))
        cyl = out['cylinders'][0]
        # gap 0 and C drops 2 -> 1: travel 1, force 2, already CLAMP.
        self.assertEqual((cyl['vented'], cyl['C'], cyl['X'], cyl['F'], cyl['mode']),
                         (1, 1, 1, 2, 'CLAMP'))
        self.assertEqual(out['inventory']['P0'], 4)
        self.assertEqual(out['inventory']['A0'], 1)
        self.assertEqual(out['inventory']['C0'], 1)
        self.assertEqual(out['inventory']['R'], 1)
        route = cyl['recovery']['routes'][0]
        self.assertEqual(route, dict(label='C0', reused=False, amount=1,
                                     destination='R', outcome='RECOVERED'))
        self.assertEqual(self.marks(name)['R'], {'C0': {'fresh': 1}})
        return out

    def test_two_splits_close_reopen_and_original_control(self):
        self.create('use-box', SEED_CHOICE)
        self.create('use-supply', SEED_CHOICE)
        self.create('auto-book', SEED_CHOICE)
        self._first_tick('use-box')
        self._first_tick('use-supply')
        self._first_tick('auto-book')

        # Book 1: tick 2 uses the recovered cell (R -> P0), the cell becomes used.
        out_r = self.step('use-box', 't2', target=5,
                           intake={'mode': 'split', 'supply': 0, 'recovery': 1})
        intake_r = out_r['pipe']['head']['intake']
        self.assertEqual((intake_r['mode'], intake_r['basis'],
                          intake_r['from_supply'], intake_r['from_recovery']),
                         ('split', 'SPECIFIED_SPLIT', 0, 1))
        self.assertEqual(out_r['pipe']['head']['injected'], 1)
        self.assertEqual(out_r['pipe']['samples'][0], 5)
        self.assertEqual(out_r['valves'][0]['mode'], 'CHARGE')
        self.assertEqual(out_r['inventory']['P0'], 4)
        self.assertEqual(out_r['inventory']['R'], 0)
        marks_r = self.marks('use-box')
        self.assertEqual(marks_r['P0']['C0'], {'used': 1})
        self.assertEqual(marks_r['P0']['P0'], {'fresh': 3})
        self.assertEqual(marks_r.get('R', {}), {})

        # Book 2: tick 2 uses the original supply S; the recovered cell stays in R.
        out_s = self.step('use-supply', 't2', target=5,
                          intake={'mode': 'split', 'supply': 1, 'recovery': 0})
        intake_s = out_s['pipe']['head']['intake']
        self.assertEqual((intake_s['from_supply'], intake_s['from_recovery']), (1, 0))
        self.assertEqual(out_s['inventory']['P0'], 4)
        self.assertEqual(out_s['inventory']['S'], 0)
        self.assertEqual(out_s['inventory']['R'], 1)
        self.assertEqual(self.marks('use-supply')['R'], {'C0': {'fresh': 1}})

        # Ordinary report tick with no directive uses the deterministic rule:
        # recovery box first, so it matches book 1's split.
        auto_event = self.event('auto-book', 't2', target=5)
        out_a = self.store.submit('step', auto_event)['result']
        intake_a = out_a['pipe']['head']['intake']
        self.assertEqual((intake_a['mode'], intake_a['basis'],
                          intake_a['from_supply'], intake_a['from_recovery']),
                         ('auto', 'RECOVERY_FIRST', 0, 1))
        self.assertEqual(out_a['inventory']['R'], 0)
        # Re-sending the same event object returns the stored receipt.
        self.assertEqual(self.store.submit('step', auto_event),
                         self.store.submit('step', auto_event))

        # Close and reopen every book through a fresh connection.
        self.store.close()
        with Store(self.path) as reopened:
            row = reopened.current('use-box')
            self.assertEqual((row['version'], row['tick']), (2, 2))
            ctrl_r = reopened.submit('step', dict(
                scene='use-box', key='t3', expected_version=2, expected_tick=2,
                target=5, intake={'mode': 'original'}))['result']
            self.assertEqual(ctrl_r['pipe']['head']['injected'], 1)
            self.assertEqual(ctrl_r['pipe']['head']['reasons'], [])
            self.assertEqual(ctrl_r['pipe']['samples'][0], 5)
            self.assertEqual(ctrl_r['valves'][0]['mode'], 'CHARGE')
            self.assertEqual(ctrl_r['inventory']['P0'], 4)
            self.assertTrue(verify(reopened, 'use-box')['ok'])

            ctrl_s = reopened.submit('step', dict(
                scene='use-supply', key='t3', expected_version=2, expected_tick=2,
                target=5, intake={'mode': 'original'}))['result']
            self.assertEqual(ctrl_s['pipe']['head']['injected'], 0)
            self.assertEqual(ctrl_s['pipe']['head']['reasons'], ['SOURCE_SHORT'])
            self.assertEqual(ctrl_s['pipe']['samples'][0], 4)
            self.assertEqual(ctrl_s['valves'][0]['mode'], 'HOLD')
            self.assertEqual(ctrl_s['inventory']['R'], 1)
            self.assertEqual(reopened.entities('use-supply')['recovery']['box']['marks']['R'],
                             {'C0': {'fresh': 1}})
            self.assertTrue(verify(reopened, 'use-supply')['ok'])


class LongHistoryAndInterrupt(RecoveryTestBase):
    """Worked example 2: same S label, different re-supply history."""

    def run_long_sequence(self, store):
        """Submit ticks 1-8 with the exact narrative directives; return replies."""
        replies = {}
        plan = [
            ('b1', dict(target=4)),
            ('b2', dict(target=6)),
            ('b3', dict(target=3)),
            ('b4', dict(target=5)),
            ('b5', dict(target=5, intake={'mode': 'split', 'supply': 0, 'recovery': 1})),
            ('b6', dict(target=3)),
            ('b7', dict(target=5, intake={'mode': 'original'})),
            ('b8', dict(target=5, intake={'mode': 'original'})),
        ]
        for key, fields in plan:
            row = store.current('long')
            event = dict(scene='long', key=key, expected_version=row['version'],
                         expected_tick=row['tick'], **fields)
            replies[key] = store.submit('step', event)['result']
        return replies

    def test_full_eight_tick_trace(self):
        self.create('long', SEED_LONG)
        r = self.run_long_sequence(self.store)

        # Ticks 1-3: plain target reports, makeup all from original S because
        # the box is still empty.
        self.assertEqual({k: r['b1']['inventory'][k] for k in ('S', 'P0', 'A0', 'C0', 'R', 'V')},
                         {'S': 12, 'P0': 4, 'A0': 0, 'C0': 1, 'R': 0, 'V': 0})
        self.assertEqual(r['b1']['valves'][0]['mode'], 'HOLD')
        self.assertEqual(r['b2']['pipe']['head']['injected'], 2)
        self.assertEqual(r['b2']['valves'][0]['mode'], 'CHARGE')
        self.assertEqual(r['b2']['valves'][0]['actual'], 2)
        self.assertEqual(r['b2']['cylinders'][0]['vented'], 0)
        self.assertIn('RESIDUAL_FLOOR', r['b2']['cylinders'][0]['reasons'])
        self.assertEqual(r['b3']['pipe']['head']['vented'], 1)
        self.assertEqual(r['b3']['valves'][0]['mode'], 'SERVICE')
        self.assertEqual(r['b3']['valves'][0]['actual'], 2)
        self.assertEqual(r['b3']['inventory']['C0'], 3)
        self.assertEqual(r['b3']['inventory']['V'], 1)

        # Tick 4: one fresh S cell discharged from the cylinder is recovered.
        c4 = r['b4']['cylinders'][0]
        self.assertEqual(c4['vented'], 1)
        self.assertEqual(c4['recovery']['recovered'], 1)
        self.assertEqual(c4['recovery']['routes'][0],
                         dict(label='S', reused=False, amount=1, destination='R',
                              outcome='RECOVERED'))
        self.assertEqual(r['b4']['inventory']['R'], 1)
        self.assertEqual(r['b4']['recovery']['box']['history'], {'S': {'fresh': 1}})
        self.assertEqual(r['b4']['recovery']['marks']['R'], {'S': {'fresh': 1}})

        # Tick 5: the specified recovered cell is re-supplied (promoted used),
        # rides the charging move into the aux, while another fresh S cell is
        # recovered; the box ends with 1 U.
        h5 = r['b5']['pipe']['head']['intake']
        self.assertEqual((h5['basis'], h5['from_supply'], h5['from_recovery']),
                         ('SPECIFIED_SPLIT', 0, 1))
        self.assertEqual(r['b5']['cylinders'][0]['recovery']['routes'][0]['outcome'], 'RECOVERED')
        marks5 = r['b5']['recovery']['marks']
        self.assertEqual(marks5['R'], {'S': {'fresh': 1}})
        self.assertEqual(marks5['A0']['S'], {'fresh': 1, 'used': 1})
        self.assertEqual(marks5['C0'], {'C0': {'fresh': 1}})

        # Tick 6: SERVICE feeds 2 U aux -> cylinder; used-first drawing puts the
        # re-supplied S cell into the cylinder ahead of the fresh one.
        self.assertEqual(r['b6']['valves'][0]['actual'], 2)
        self.assertEqual(r['b6']['cylinders'][0]['vented'], 0)
        marks6 = r['b6']['recovery']['marks']
        self.assertEqual(marks6['C0']['S'], {'fresh': 1, 'used': 1})
        self.assertEqual(marks6['C0']['C0'], {'fresh': 1})
        self.assertEqual(r['b6']['inventory']['C0'], 3)

        # Ticks 7-8 are original-supply control reports.
        route7 = r['b7']['cylinders'][0]['recovery']['routes'][0]
        self.assertEqual((route7['label'], route7['reused'], route7['destination'], route7['outcome']),
                         ('S', True, 'V', 'ALREADY_RESUPPLIED'))
        self.assertEqual(r['b7']['cylinders'][0]['vented'], 1)
        self.assertEqual(r['b7']['inventory']['R'], 1)
        self.assertEqual(r['b7']['valves'][0]['mode'], 'CHARGE')
        route8 = r['b8']['cylinders'][0]['recovery']['routes'][0]
        self.assertEqual((route8['label'], route8['reused'], route8['destination'], route8['outcome']),
                         ('S', False, 'R', 'RECOVERED'))
        self.assertEqual(r['b8']['cylinders'][0]['vented'], 1)
        self.assertEqual(r['b8']['inventory']['R'], 2)
        self.assertEqual(r['b8']['inventory']['C0'], 1)

        # Full per-label reconciliation and total conservation (16 S + 1 C0).
        final_marks = self.marks('long')
        self.assertEqual(final_marks, {
            'S': {'S': {'fresh': 5}},
            'P0': {'S': {'fresh': 4}},
            'A0': {'S': {'fresh': 2}},
            'C0': {'C0': {'fresh': 1}},
            'R': {'S': {'fresh': 2}},
            'V': {'S': {'fresh': 2, 'used': 1}},
        })
        self.assertEqual(sum(sum(cell.values()) for table in final_marks.values()
                             for cell in table.values()), 17)
        self.assertEqual(r['b8']['accounting']['total'], 17)
        self.assertEqual(verify(self.store, 'long')['ok'], True)

    def test_interrupt_at_tick7_reopen_replay_and_resend(self):
        self.create('long', SEED_LONG)
        # Commit ticks 1-6 only.
        plan = [
            ('b1', dict(target=4)), ('b2', dict(target=6)), ('b3', dict(target=3)),
            ('b4', dict(target=5)),
            ('b5', dict(target=5, intake={'mode': 'split', 'supply': 0, 'recovery': 1})),
            ('b6', dict(target=3)),
        ]
        b5_event = None
        for key, fields in plan:
            row = self.store.current('long')
            event = dict(scene='long', key=key, expected_version=row['version'],
                         expected_tick=row['tick'], **fields)
            if key == 'b5':
                b5_event = event
            self.store.submit('step', event)
        before = self.store.show('long')
        self.assertEqual((before['version'], before['tick']), (6, 6))

        # Tick 7 fails inside the commit hook: the whole transaction rolls back.
        row = self.store.current('long')
        b7_event = dict(scene='long', key='b7', expected_version=row['version'],
                        expected_tick=row['tick'], target=5,
                        intake={'mode': 'original'})
        self.rejected('TRANSACTION_FAILED', self.store.submit, 'step', b7_event,
                      before_commit=interrupt)

        # A reopened reader sees the scene stopped at tick 6, entities included.
        with Store(self.path, readonly=True) as ro:
            self.assertEqual(ro.show('long'), before)
            self.assertEqual(ro.current('long')['tick'], 6)

        # Re-report tick 7 and continue with tick 8 on a fresh writable handle;
        # the分流 result must be the same as the uninterrupted trace.
        with Store(self.path) as reopened:
            r7 = reopened.submit('step', dict(b7_event, expected_version=6, expected_tick=6))['result']
            self.assertEqual(r7['cylinders'][0]['recovery']['routes'][0]['outcome'],
                             'ALREADY_RESUPPLIED')
            self.assertEqual(r7['inventory']['R'], 1)
            row = reopened.current('long')
            b8 = dict(scene='long', key='b8', expected_version=row['version'],
                      expected_tick=row['tick'], target=5, intake={'mode': 'original'})
            r8 = reopened.submit('step', b8)['result']
            self.assertEqual(r8['cylinders'][0]['recovery']['routes'][0]['outcome'], 'RECOVERED')
            self.assertEqual(r8['inventory']['R'], 2)
            self.assertEqual(reopened.entities('long')['recovery']['box']['marks'], {
                'S': {'S': {'fresh': 5}},
                'P0': {'S': {'fresh': 4}},
                'A0': {'S': {'fresh': 2}},
                'C0': {'C0': {'fresh': 1}},
                'R': {'S': {'fresh': 2}},
                'V': {'S': {'fresh': 2, 'used': 1}},
            })

            # Re-sending the already committed tick 5 returns the original receipt.
            stored = json.loads(reopened.db.execute(
                "SELECT receipt FROM events WHERE scene='long' AND key='b5'").fetchone()[0])
            again = reopened.submit('step', b5_event)
            self.assertEqual(again, stored)
            self.assertEqual(again['version'], 5)

            audited = verify(reopened, 'long')
            self.assertEqual(audited['result']['verified_events'], 8)
            self.assertTrue(audited['ok'])

        # The original handle can still audit the committed history.
        self.assertTrue(verify(self.store, 'long')['ok'])

    def test_show_entries_separate_exhaust_recovery_resupply_and_discard(self):
        self.create('long', SEED_LONG)
        self.run_long_sequence(self.store)
        entries = self.entries('long')

        def movements(domain, phase, **query):
            return [e for e in entries if e['domain'] == domain and e['phase'] == phase
                    and all(e.get(k) == v for k, v in query.items())]

        captures = movements('cylinder', 'exhaust', destination='R')
        self.assertEqual([(e['version'], e['amount'], e['recovery']['outcome']) for e in captures],
                         [(4, 1, 'RECOVERED'), (5, 1, 'RECOVERED'), (8, 1, 'RECOVERED')])
        used_discards = movements('cylinder', 'exhaust', destination='V')
        routed_used = [e for e in used_discards if e.get('recovery', {}).get('outcome')
                       == 'ALREADY_RESUPPLIED']
        self.assertEqual([(e['version'], e['lots']) for e in routed_used], [(7, {'S': 1})])
        resupplies = movements('pipe', 'head', source='R', destination='P0')
        self.assertEqual([(e['version'], e['amount'], e['recovery']['role']) for e in resupplies],
                         [(5, 1, 'resupply')])
        head_vents = movements('pipe', 'head', source='P0', destination='V')
        self.assertEqual([e['version'] for e in head_vents], [3, 6])
        trace = [(e['version'], e['domain'], e['phase'], e.get('outcomes'))
                  for e in entries if e['domain'] == 'recovery']
        self.assertEqual(trace, [
            (4, 'recovery', 'capture', ['RECOVERED']),
            (5, 'recovery', 'resupply', None),
            (5, 'recovery', 'capture', ['RECOVERED']),
            (7, 'recovery', 'discard', ['ALREADY_RESUPPLIED']),
            (8, 'recovery', 'capture', ['RECOVERED']),
        ])
        # Every cylinder relief actually moved the adjudicated amount off C.
        exhaust_amounts = {(e['version'], e['index']): e['amount']
                           for e in movements('cylinder', 'exhaust')}
        self.assertEqual(exhaust_amounts[(1, 0)], 0)
        self.assertEqual(exhaust_amounts[(2, 0)], 0)
        self.assertEqual(exhaust_amounts[(3, 0)], 0)
        for version in (4, 5, 7, 8):
            self.assertEqual(exhaust_amounts[(version, 0)], 1)


class SplitValidationAndAutoRule(RecoveryTestBase):
    def test_invalid_split_is_whole_transaction_rollback(self):
        self.create('box', SEED_CHOICE)
        self.step('box', 't1', target=None)  # version 1 tick 1: P=4, S=1, R=1

        def submit_raw(key, **fields):
            row = self.store.current('box')
            event = dict(scene='box', key=key, expected_version=row['version'],
                         expected_tick=row['tick'], **fields)
            return self.store.submit('step', event)

        # Total must equal the tick's allowed makeup (target diff capped at 4).
        self.rejected('INVALID_INPUT', submit_raw, 'bad-total', target=5,
                      intake={'mode': 'split', 'supply': 1, 'recovery': 1})
        # Specified recovery exceeds box stock.
        self.rejected('INVALID_INPUT', submit_raw, 'bad-r-stock', target=6,
                      intake={'mode': 'split', 'supply': 0, 'recovery': 2})
        # Specified supply exceeds original stock.
        self.rejected('INVALID_INPUT', submit_raw, 'bad-s-stock', target=6,
                      intake={'mode': 'split', 'supply': 2, 'recovery': 0})
        # Negative / wrong types.
        self.rejected('INVALID_INPUT', submit_raw, 'bad-neg', target=5,
                      intake={'mode': 'split', 'supply': -1, 'recovery': 1})
        self.rejected('INVALID_INPUT', submit_raw, 'bad-type', target=5,
                      intake={'mode': 'split', 'supply': 1.0, 'recovery': 0})
        self.rejected('INVALID_INPUT', submit_raw, 'bad-mode', target=5,
                      intake={'mode': 'weird'})
        # No event committed and version/tick untouched.
        row = self.store.current('box')
        self.assertEqual((row['version'], row['tick']), (1, 1))
        self.assertEqual(self.store.db.execute(
            "SELECT COUNT(*) FROM events WHERE scene='box'").fetchone()[0], 1)
        # The rejected key can be reused with a valid payload (whole return).
        reply = submit_raw('bad-total', target=5,
                           intake={'mode': 'split', 'supply': 0, 'recovery': 1})
        self.assertEqual(reply['version'], 2)

    def test_recovery_directive_without_box_rejected(self):
        self.create('nobox', {'supply': 4, 'cars': [{'pipe': 1, 'aux': 0, 'cyl': 0, 'gap': 0}]})
        details = self.rejected('INVALID_INPUT', self.step, 'nobox', 'x1', target=5,
                                intake={'mode': 'split', 'supply': 0, 'recovery': 1})
        self.assertEqual(details.get('reason'), 'NO_RECOVERY_BOX')
        self.assertEqual(self.store.current('nobox')['version'], 0)

    def test_split_on_null_or_venting_target_rejected(self):
        self.create('vent', SEED_CHOICE)
        self.step('vent', 't1', target=None)
        self.rejected('INVALID_INPUT', self.step, 'vent', 'bad-null', target=None,
                      intake={'mode': 'split', 'supply': 0, 'recovery': 1})
        # After tick 1 P0=4; target 3 is a vent tick, a charging split is invalid.
        self.rejected('INVALID_INPUT', self.step, 'vent', 'bad-vent', target=3,
                      intake={'mode': 'split', 'supply': 1, 'recovery': 0})
        self.assertEqual(self.store.current('vent')['version'], 1)

    def test_blocked_exhaust_has_zero_recovery_income(self):
        seed = {'supply': 1, 'cars': [{'pipe': 5, 'aux': 0, 'cyl': 3, 'gap': 0}],
                'recovery': {'capacity': 2}}
        self.create('blocked', seed)
        out1 = self.step('blocked', 't1', target=None)
        self.assertEqual(out1['cylinders'][0]['recovery']['recovered'], 1)
        self.assertEqual(out1['inventory']['R'], 1)
        self.store.submit('cylinder set',
                          self.event('blocked', 'set-block', index=0, blocked=True))
        out2 = self.step('blocked', 't2', target=5, intake={'mode': 'original'})
        cyl2 = out2['cylinders'][0]
        self.assertEqual(cyl2['vented'], 0)
        self.assertIn('EXHAUST_BLOCKED', cyl2['reasons'])
        self.assertNotIn('recovery', cyl2)
        self.assertEqual(out2['inventory']['R'], 1)
        self.assertEqual(out2['inventory']['C0'], 2)
        self.assertEqual(out2['inventory']['V'], 0)
        self.assertTrue(verify(self.store, 'blocked')['ok'])

    def test_auto_rule_is_deterministic_and_fills_allowed_amount(self):
        class StubLedger:
            def __init__(self, amounts):
                self._amounts = amounts

            def amount(self, container):
                return self._amounts[container]

        # Recovery-first: box stock consumed before original supply.
        box = RecoveryBox(2, {'R': {'S': {'fresh': 2}}, 'S': {'S': {'fresh': 5}}})
        plan = box.plan_head(StubLedger({'P0': 0, 'S': 5}), 8, None)
        self.assertEqual((plan['mode'], plan['basis'], plan['from_recovery'],
                          plan['from_supply'], plan['injected'], plan['reasons']),
                         ('auto', 'RECOVERY_FIRST', 2, 2, 4, ['RATE_LIMIT']))
        # When the box cannot cover the need, the original box tops up; combined
        # shortage is reported as SOURCE_SHORT.
        box2 = RecoveryBox(8, {'R': {'S': {'fresh': 1}}, 'S': {'S': {'fresh': 1}}})
        plan2 = box2.plan_head(StubLedger({'P0': 0, 'S': 1}), 8, None)
        self.assertEqual((plan2['from_recovery'], plan2['from_supply'], plan2['injected'],
                          plan2['reasons']), (1, 1, 2, ['SOURCE_SHORT', 'RATE_LIMIT']))
        # Original-only never touches R and reports the empty source.
        box3 = RecoveryBox(2, {'R': {'S': {'fresh': 1}}, 'S': {'S': {'fresh': 0}}})
        plan3 = box3.plan_head(StubLedger({'P0': 4, 'S': 0}), 5,
                               {'mode': 'original'})
        self.assertEqual((plan3['from_supply'], plan3['from_recovery'], plan3['reasons']),
                         (0, 0, ['SOURCE_SHORT']))
        self.assertEqual(box3.stored, 1)

    def test_token_drawing_uses_label_order_then_used_first(self):
        box = RecoveryBox(2, {'C0': {'S': {'fresh': 1, 'used': 1}, 'C0': {'fresh': 2}}})
        labels = ['S', 'P0', 'A0', 'C0']
        self.assertEqual(box.draw('C0', 1, labels),
                         [{'label': 'S', 'used': True, 'amount': 1}])
        self.assertEqual(box.draw('C0', 2, labels), [
            {'label': 'S', 'used': True, 'amount': 1},
            {'label': 'S', 'used': False, 'amount': 1}])
        # Label order across tags is preserved: S is exhausted before C0.
        self.assertEqual(box.draw('C0', 3, labels), [
            {'label': 'S', 'used': True, 'amount': 1},
            {'label': 'S', 'used': False, 'amount': 1},
            {'label': 'C0', 'used': False, 'amount': 1}])
        # Drawing is a read-only plan.
        self.assertEqual(box.stored, 0)

    def test_box_full_routes_fresh_cell_to_v_without_hindering_relief(self):
        # Capacity 1 box already holds one fresh cell after tick 1.  Tick 2 uses
        # original supply only (so the box stays full); the next cylinder
        # exhaust must still relieve the full 1 U and send the new cell to V
        # as BOX_FULL instead of blocking the relief.
        seed = {'supply': 1, 'cars': [{'pipe': 5, 'aux': 0, 'cyl': 3, 'gap': 0}],
                'recovery': {'capacity': 1}}
        self.create('full', seed)
        out1 = self.step('full', 't1', target=None)
        self.assertEqual((out1['valves'][0]['mode'], out1['pipe']['samples'][0]),
                         ('CHARGE', 5))
        self.assertEqual(out1['cylinders'][0]['vented'], 1)
        self.assertEqual(out1['cylinders'][0]['recovery']['routes'][0]['outcome'],
                         'RECOVERED')
        self.assertEqual(out1['inventory']['R'], 1)
        self.assertEqual(out1['inventory']['C0'], 2)
        out2 = self.step('full', 't2', target=5, intake={'mode': 'original'})
        cyl2 = out2['cylinders'][0]
        self.assertEqual(cyl2['vented'], 1)  # relief settles on the real outflow
        route = cyl2['recovery']['routes'][0]
        self.assertEqual((route['destination'], route['outcome']), ('V', 'BOX_FULL'))
        self.assertEqual(out2['inventory']['R'], 1)
        self.assertEqual(out2['inventory']['C0'], 1)
        self.assertEqual(out2['inventory']['V'], 1)
        self.assertTrue(verify(self.store, 'full')['ok'])


class CliEntrypoint(RecoveryTestBase):
    def test_cli_init_step_show_audit_with_recovery(self):
        executable = sys.executable or shutil.which('python3') or os.readlink('/proc/self/exe')

        def cli(*args, code=0):
            process = subprocess.run([executable, '-B', '-m', 'rail_air_brake',
                                      '--db', str(self.path), *args],
                                     cwd=ROOT, text=True, capture_output=True,
                                     env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
            self.assertEqual(process.returncode, code, process.stderr + process.stdout)
            return json.loads(process.stdout)

        work = Path(self.temp.name)
        seed_path = work / 'seed.json'
        seed_path.write_text(json.dumps(dict(scene='cli-rec', mode='joint',
                                             rule_version=1, seed=SEED_CHOICE)))
        cli('init', '--seed', str(seed_path))
        t1 = work / 't1.json'
        t1.write_text(json.dumps(dict(scene='cli-rec', key='c1', expected_version=0,
                                     expected_tick=0, target=None)))
        reply1 = cli('step', '--input', str(t1))
        self.assertEqual((reply1['ok'], reply1['version'], reply1['tick']), (True, 1, 1))
        self.assertEqual(reply1['result']['inventory']['R'], 1)
        t2 = work / 't2.json'
        t2.write_text(json.dumps(dict(scene='cli-rec', key='c2', expected_version=1,
                                      expected_tick=1, target=5,
                                      intake={'mode': 'split', 'supply': 0, 'recovery': 1})))
        reply2 = cli('step', '--input', str(t2))
        self.assertEqual(reply2['result']['pipe']['head']['intake']['from_recovery'], 1)
        shown = cli('show', '--scene', 'cli-rec')
        self.assertIn('recovery', shown['result']['entities'])
        audited = cli('audit', '--scene', 'cli-rec')
        self.assertEqual(audited['result']['verified_events'], 2)

        bad = work / 'bad.json'
        bad.write_text(json.dumps(dict(scene='cli-rec', key='bad', expected_version=2,
                                       expected_tick=2, target=5,
                                       intake={'mode': 'split', 'supply': 5, 'recovery': 5})))
        failure = cli('step', '--input', str(bad), code=1)
        self.assertEqual(failure['error'], 'INVALID_INPUT')


class PublicOracleStillGreen(unittest.TestCase):
    def test_public_token_oracle_unchanged(self):
        self.assertEqual(verify_public(), 49)


if __name__ == '__main__':
    unittest.main()
