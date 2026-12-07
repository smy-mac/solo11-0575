import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from rail_air_brake import cylinder, pipe, valve
from rail_air_brake.audit import verify
from rail_air_brake.demo import run_demo
from rail_air_brake.input import Error, load
from rail_air_brake.recheck import verify_public
from rail_air_brake.store import Store


ROOT = Path(__file__).resolve().parents[1]


class Baseline(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'rail.db'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.store.initialize()

    def create(self, mode, seed, name='rail'):
        doc = dict(scene=name, mode=mode, rule_version=1, seed=seed)
        self.store.create(doc)
        return doc

    def event(self, name='rail', **fields):
        scene = self.store.current(name)
        return dict(scene=name, key=f'k{scene["version"]}', expected_version=scene['version'],
                    expected_tick=scene['tick'], **fields)

    def call(self, op, name='rail', **fields):
        return self.store.submit(op, self.event(name, **fields))['result']

    def rejected(self, code, function, *args, **kwargs):
        with self.assertRaises(Error) as ctx:
            function(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception.details

    def test_imports_from_workspace(self):
        for module in (pipe, valve, cylinder):
            print(module.__file__, flush=True)
            self.assertEqual(Path(module.__file__).resolve(), ROOT / 'rail_air_brake' / (module.__name__.split('.')[-1] + '.py'))

    def test_public_demo_replay_and_oracle(self):
        before = run_demo(self.store)
        self.assertEqual(run_demo(self.store), before)
        self.assertEqual((len(before['result']['scenes']), before['version'], before['tick']), (14, 47, 34))
        self.assertEqual(verify_public(), 49)
        entries = self.store.show('demo-joint-short')['result']['entries']
        initial_force = next(r for r in entries if r['phase'] == 'force')
        self.assertEqual((initial_force['F'], initial_force['sources']), (0, {'A0': 1}))

    def test_pipe_frozen_flows_half_gap_and_source_limits(self):
        self.create('pipe', {'supply': 1, 'cars': [{'pipe': 0}, {'pipe': 5}, {'pipe': 0}, {'pipe': 1}]})
        out = self.call('pipe step', target=8)
        self.assertEqual(out['pipe']['head']['reasons'], ['SOURCE_SHORT', 'RATE_LIMIT'])
        self.assertEqual(out['pipe']['head']['residual'], 7)
        self.assertEqual([r['flow'] for r in out['pipe']['edges']], [-2, 2, 0])
        self.assertEqual(out['pipe']['edges'][2]['reason'], 'HALF_TRUNCATED')
        self.assertEqual(out['balances']['P0'], {'P1': 2, 'S': 1})
        self.assertEqual(out['balances']['P2'], {'P1': 2})
        self.call('pipe set', kind='leak', index=2, rate=8)
        out = self.call('pipe step', target=None)
        self.assertTrue(out['pipe']['leaks'][2]['limited'])
        self.assertEqual(out['inventory']['P2'], 0)
        self.assertTrue(verify(self.store, 'rail')['ok'])

    def test_valve_equalities_full_aux_and_combined_limits(self):
        self.create('valve', {'pipe': 4, 'aux': 8, 'cyl': 5})
        for p, expected in [(5, 'CHARGE'), (4, 'HOLD'), (3, 'SERVICE'), (1, 'EMERGENCY')]:
            out = self.call('valve step', pipe=p)
            self.assertEqual(out['valves'][0]['mode'], expected)
            if p == 5:
                self.assertEqual(out['valves'][0]['actual'], 0)
                self.assertIn('AUX_FULL', out['valves'][0]['reasons'])
        self.create('valve', {'pipe': 4, 'aux': 1, 'cyl': 6}, 'limited')
        out = self.call('valve step', 'limited', pipe=3)
        self.assertEqual(out['valves'][0]['reasons'], ['AUX_SHORT', 'CYL_CAPACITY'])
        self.assertEqual(out['balances']['RETURN'], {'P0': 4})
        self.assertEqual(out['balances']['P0'], {'B1': 3})
        details = self.rejected('RESET_BLOCKED', self.call, 'valve reset', 'limited', index=0)
        self.assertEqual(details['unmet'], ['NOT_LATCHED', 'PRESSURE_LOW', 'CYL_PRESSURIZED'])

    def test_cylinder_capacity_gap_saturation_and_residual(self):
        self.create('cylinder', {'cyl': 5, 'gap': 4})
        out = self.call('cylinder step', feed=3, release=False)
        self.assertEqual((out['feed']['actual'], out['feed']['unfilled']), (1, 2))
        rig = out['cylinders'][0]
        self.assertEqual((rig['X'], rig['F'], rig['mode'], rig['saturated']), (4, 0, 'TAKEUP', True))
        self.assertEqual(rig['sources'], {'C0': 5, 'B1': 1})
        for expected in [5, 4, 3, 2, 1, 1]:
            out = self.call('cylinder step', feed=0, release=True)
            self.assertEqual(out['inventory']['C0'], expected)
        self.assertIn('RESIDUAL_FLOOR', out['cylinders'][0]['reasons'])
        self.assertEqual(out['balances']['C0'], {'B1': 1})

    def test_strict_input_mode_and_seed_conflicts(self):
        doc = self.create('cylinder', {'cyl': 0, 'gap': 0})
        self.assertEqual(self.store.create(dict(reversed(list(doc.items()))))['version'], 0)
        self.rejected('SEED_CONFLICT', self.store.create, dict(doc, seed={'cyl': 1, 'gap': 0}))
        self.rejected('UNSUPPORTED_VERSION', self.store.create, dict(doc, rule_version=2))
        self.rejected('MODE_MISMATCH', self.call, 'step', target=0)
        for fields in [dict(feed=True, release=False), dict(feed=1, release=True),
                       dict(feed=0, release=0), dict(feed=1, release=False, gap=0), dict(feed=1)]:
            self.rejected('INVALID_INPUT', self.call, 'cylinder step', **fields)
        bad = self.path.with_suffix('.json')
        for data in ['{"a":1,"a":2}', '{"a":1.5}', '{"a":NaN}', '{"a":Infinity}', '{']:
            bad.write_text(data)
            self.rejected('INVALID_INPUT', load, bad)
        self.assertEqual(self.store.current('rail')['version'], 0)

    def test_idempotency_version_tick_and_event_limit(self):
        self.create('cylinder', {'cyl': 0, 'gap': 0})
        first = self.event(feed=1, release=False)
        receipt = self.store.submit('cylinder step', first)
        self.call('cylinder set', index=0, blocked=False)
        self.assertEqual(self.store.submit('cylinder step', dict(reversed(list(first.items())))), receipt)
        self.rejected('EVENT_CONFLICT', self.store.submit, 'cylinder step', dict(first, feed=0))
        probe = self.event(feed=0, release=False)
        self.rejected('STALE_VERSION', self.store.submit, 'cylinder step', dict(probe, expected_version=0))
        self.rejected('STALE_TICK', self.store.submit, 'cylinder step', dict(probe, expected_tick=0))
        for _ in range(510):
            self.call('cylinder set', index=0, blocked=False)
        self.rejected('LIMIT', self.call, 'cylinder step', feed=0, release=False)
        self.assertEqual(self.store.submit('cylinder step', first), receipt)

    def test_rollback_reopen_reuse_key_and_detect_tamper(self):
        self.create('cylinder', {'cyl': 2, 'gap': 1})
        baseline = self.store.show('rail')
        event = self.event(feed=2, release=False)
        def fail():
            raise RuntimeError('injected')
        self.rejected('TRANSACTION_FAILED', self.store.submit, 'cylinder step', event, before_commit=fail)
        with Store(self.path) as reopened:
            self.assertEqual(reopened.show('rail'), baseline)
            reply = reopened.submit('cylinder step', event)
            self.assertEqual(reopened.submit('cylinder step', event), reply)
            self.assertTrue(verify(reopened, 'rail')['ok'])
            record = reopened.db.execute("SELECT body FROM entries WHERE ordinal=0").fetchone()[0]
            tampered = json.loads(record)
            tampered['amount'] = 99
            reopened.db.execute('UPDATE entries SET body=? WHERE ordinal=0', (json.dumps(tampered),))
        with Store(self.path, readonly=True) as reopened:
            result = self.rejected('INVARIANT', verify, reopened, 'rail')
            self.assertEqual(result['divergence']['version'], 1)
            self.assertEqual(result['divergence']['field'], 'entries[0].body.amount')

    def test_two_writers_same_version(self):
        self.create('cylinder', {'cyl': 0, 'gap': 0})
        initial = self.event(feed=1, release=False)
        locked, release, attempted, competing_sql = Event(), Event(), Event(), Event()
        def pause():
            locked.set()
            if not release.wait(5):
                raise RuntimeError('test timeout')
        def write_first():
            with Store(self.path) as connection:
                return connection.submit('cylinder step', initial, before_commit=pause)
        def write_second():
            with Store(self.path) as connection:
                def trace(sql):
                    if sql == 'BEGIN IMMEDIATE':
                        competing_sql.set()
                connection.db.set_trace_callback(trace)
                attempted.set()
                return self.rejected('STALE_VERSION', connection.submit, 'cylinder step', dict(initial, key='other'))
        with ThreadPoolExecutor(2) as pool:
            one = pool.submit(write_first)
            try:
                self.assertTrue(locked.wait(5))
                two = pool.submit(write_second)
                self.assertTrue(attempted.wait(5))
                self.assertTrue(competing_sql.wait(5))
            finally:
                release.set()
            self.assertEqual(one.result()['version'], 1)
            self.assertEqual(two.result()['version'], 1)
        self.assertEqual(self.store.show('rail')['version'], 1)

    def test_cli_all_independent_entrypoints(self):
        executable = sys.executable or shutil.which('python3') or os.readlink('/proc/self/exe')

        def cli(*args, code=0):
            process = subprocess.run([executable, '-B', '-m', 'rail_air_brake', '--db', str(self.path), *args],
                                     cwd=ROOT, text=True, capture_output=True, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
            self.assertEqual(process.returncode, code, process.stderr + process.stdout)
            return json.loads(process.stdout)
        path = self.path.with_suffix('.json')
        def put(value):
            path.write_text(json.dumps(value))
            return str(path)
        for mode, seed, fields in [('cylinder', {'cyl': 0, 'gap': 1}, {'feed': 2, 'release': False}),
                                   ('valve', {'pipe': 3, 'aux': 4, 'cyl': 0}, {'pipe': 3}),
                                   ('pipe', {'supply': 4, 'cars': [{'pipe': 2}]}, {'target': 4})]:
            cli('init', '--seed', put(dict(scene=mode, mode=mode, rule_version=1, seed=seed)))
            reply = cli(mode, 'step', '--input', put(self.event(mode, **fields)))
            self.assertEqual(reply['tick'], 1)
            self.assertEqual(cli('show', '--scene', mode)['version'], 1)
            self.assertEqual(cli('audit', '--scene', mode)['result']['verified_events'], 1)
        reply = cli('valve', 'reset', '--input', put(self.event('valve', index=0)), code=1)
        self.assertEqual((reply['error'], reply['version']), ('RESET_BLOCKED', 1))
