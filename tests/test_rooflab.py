import json
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from fractions import Fraction

import rooflab
from rooflab import audit, membrane, rail, storm
from rooflab.demo import Handover, demo, joint_setup, pair, zones
from rooflab.model import Error, dump, read
from rooflab.store import Store

ROOT = Path(__file__).resolve().parents[1]


class RoofTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'roof.sqlite'
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.store.init()

    def fresh(self, name='case', **kwargs):
        run = Handover(self.store, name)
        run.send('storm.setup', **joint_setup(**kwargs))
        return run

    def assert_error(self, run, code, reason, action, **data):
        with self.assertRaises(Error) as failure:
            run.send(action, **data)
        self.assertEqual(failure.exception.code, code)
        self.assertIn(reason, failure.exception.reasons)

    def reopen(self, run):
        self.store.db.close()
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        run.store = self.store

    def call_cli(self, *args, code=0):
        result = subprocess.run([sys.executable or shutil.which('python3') or str(Path('/proc/self/exe').resolve()), '-B', '-m', 'rooflab', '--db', str(self.path), *args],
                                cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def fixture(self, domain, verb, name, code=0):
        return self.call_cli(domain, verb, str(ROOT / 'fixtures' / (name+'.json')), code=code)

    def test_cli_benches_and_import(self):
        self.assertEqual(Path(rooflab.__file__).resolve(), ROOT/'rooflab'/'__init__.py')
        self.fixture('rail', 'setup', 'rail')
        self.fixture('rail', 'start', 'rail-start')
        result = self.fixture('rail', 'step', 'rail-step')['quantities']['result']
        self.assertEqual(result['traction'], pair('6/1', '6/1'))
        self.assertEqual(result['loads']['wheels']['L'], dict(front='3/1', rear='3/1'))
        self.fixture('rail', 'setup', 'rail-low-drive')
        self.fixture('rail', 'start', 'rail-low-drive-start')
        refusal = self.fixture('rail', 'step', 'rail-low-drive-step', 3)
        self.assertEqual(refusal['reasons'], ['TRACTION_L'])
        self.assertFalse(refusal['quantities']['loads']['overloaded'])
        self.assertEqual(self.call_cli('rail', 'query', 'rail-low-drive')['segments'], {})
        self.fixture('membrane', 'setup', 'membrane')
        self.fixture('membrane', 'temperature', 'membrane-warm')
        warm = self.call_cli('membrane', 'inspect', 'membrane')['current']['1']
        self.assertEqual((warm['tension'], warm['sag'], warm['state']), ('8/1','1/4','OK'))
        self.fixture('membrane', 'temperature', 'membrane-hot')
        hot = self.call_cli('membrane', 'query', 'membrane')['current']['1']
        self.assertEqual((hot['extension'], hot['tension'], hot['sag'], hot['state']), ('1/4','15/2','4/15','SLACK'))
        for case, spill in [('storm','0/1'), ('storm-spill','1/1')]:
            self.fixture('storm', 'setup', case)
            self.fixture('storm', 'tick', case+'-tick')
            data = self.call_cli('storm', 'balance', case)
            self.assertEqual(data['balance']['spill'], spill)
            self.assertEqual(data['gutter'], '1/1')
            self.assertEqual('OVERFLOW' in data['open'], case == 'storm-spill')
        self.fixture('storm', 'service', 'storm-excess-pump', 3)
        for case in ('storm', 'storm-spill', 'membrane', 'rail', 'rail-low-drive'):
            self.assertEqual(self.call_cli('audit', case)['differences'], [])

    def test_drive_recovery_after_reopen_known_and_unknown(self):
        for unknown in (False, True):
            run = self.fresh(f'drive-{unknown}')
            run.start()
            self.assertEqual(set(run.move(1, 2, 2, code=3)['candidate'].values()), {'8/1'})
            run.move(1)
            interrupted = run.move(2, action='interrupt', evidence=True, actual=None if unknown else pair(1,0))
            self.assertEqual(interrupted['position'], None if unknown else pair('8/1','7/1'))
            self.reopen(run)
            self.assertEqual(run.snapshot()['rail_state'], 'FAULT')
            self.assertEqual(run.snapshot()['segments']['4']['before'], pair(7,7))
            self.assertEqual(run.snapshot()['orders']['travel']['status'], 'SUSPENDED')
            run.resume(3)
            self.assert_error(run, 4, 'INCIDENT_GENERATION', 'rail.locate', evidence=True,
                              generation=0, position=pair(8,7), repaired=True)
            run.send('rail.locate', code=3, evidence=True, generation=1, position=pair(9,7), repaired=True)
            run.send('rail.locate', evidence=True, generation=1, position=pair(8,7), repaired=True)
            corrected = run.move(3, 0, 1, action='align', generation=1)
            self.assertEqual(corrected['result']['traction'], pair('0/1','6/1'))
            run.clear(corrected['references'], 'DRIVE', action='rail.clear')
            run.resume()
            run.move(4)
            run.move(5)
            locked = run.send('rail.lock')['result']
            self.assertEqual(locked['locks']['L']['demand'], '10/1')
            self.assertEqual(run.snapshot()['orders']['travel']['status'], 'ARRIVED')
            self.assertFalse(audit.audit(self.store, run.name)['differences'])

    def test_rain_recovery_conservation_and_peak_history(self):
        run = self.fresh()
        run.start()
        first = run.tick(1, 8)['result']
        self.assertEqual([first['zones']['1'][k] for k in ('peak','out','after','sag')], ['1/1','2/1','6/1','4/5'])
        self.assertEqual(run.move(1)['result']['traction'], pair('21/2','15/2'))
        wet = run.tick(2, 8, 8)
        row = wet['result']
        self.assertEqual([row['zones']['1'][k] for k in ('peak','out','after','sag')], ['8/5','4/5','66/5','38/25'])
        self.assertEqual((row['gutter_in'], row['spill']), ('14/5','9/5'))
        self.assertEqual(rail.loads(run.snapshot())['wheels']['L']['front'].as_integer_ratio(), (87,10))
        self.reopen(run)
        state = run.snapshot()
        self.assertEqual((state['rail_state'], state['position']), ('PARKED', pair(7,7)))
        self.assertEqual(json.loads(dump(storm.balance(state))), dict(balanced=True, incoming='24/1', initial='0/1',
                         inventory='101/5', out='2/1', spill='9/5', removed='0/1'))
        failures = {key: 1 for key in wet['incident_reasons']}
        run.send('storm.service', evidence=True, gutter=1, zones=zones('13.2', 6), incidents=failures)
        self.assertEqual(storm.latest_tick(run.snapshot())['zones']['1']['peak'].as_integer_ratio(), (8,5))
        run.resume(3)
        dry = run.tick(3)
        self.assertEqual(dry['result']['zones']['1']['peak'], '1/5')
        run.clear(dry['references'], *failures)
        run.resume()
        run.move(2)
        state = run.snapshot()
        self.assertEqual(state['position'], pair(8,8))
        self.assertEqual(storm.balance(state)['removed'].as_integer_ratio(), (101,5))
        self.assertEqual(storm.balance(state)['spill'].as_integer_ratio(), (9,5))
        self.assertTrue(storm.balance(state)['balanced'])
        self.assertEqual(audit.audit(self.store, run.name)['code'], 0)

    def test_wind_lock_overload_and_thermal_handover(self):
        run = self.fresh(position=10, engaged=True)
        run.tick(1, wind=3)
        self.assertEqual(run.send('rail.unlock', code=3)['locks']['L']['demand'], '15/1')
        run.tick(2, wind=4)
        state = run.snapshot()
        self.assertEqual(state['lock'], 'ENGAGED')
        self.assertEqual(rail.lock_loads(state), pair(dict(demand=22, excess=7), dict(demand=22, excess=7)))
        calm = run.tick(3)
        self.assert_error(run, 4, 'INCIDENT_GENERATION', 'storm.clear', evidence=True,
                          incidents={'LOCK_LOAD': dict(generation=0, reference=calm['references']['LOCK_LOAD'])})
        run.clear(calm['references'], 'LOCK_LOAD')
        run.send('membrane.temperature', evidence=True, observation=1, temperatures=zones(45,45))
        run.send('rail.unlock', code=3)
        warm = run.send('membrane.temperature', evidence=True, observation=2, temperatures=zones(40,40))
        self.assertEqual(warm['result']['2']['tension'], '8/1')
        run.clear(warm['references'], 'SLACK')
        run.send('rail.unlock')
        run.start(0)
        run.move(1,-1,-1)
        self.reopen(run)
        state = run.snapshot()
        self.assertEqual((state['lock'],state['position'],rail.wind(state)), ('RELEASED',pair(9,9),2))
        self.assertEqual(set(state['incidents']), {'LOCK_LOAD','SLACK'})
        self.assertTrue(all(items[0]['closed'] for items in state['incidents'].values()))
        self.assertEqual(audit.audit(self.store, run.name)['code'], 0)

    def test_closed_direction_alignment_single_side_and_bounds(self):
        run = self.fresh(position=3)
        run.start(0)
        run.move(1,-1,-1,action='interrupt',actual=pair(-1,0),evidence=True)
        run.send('rail.locate', evidence=True, generation=1, position=pair(2,3), repaired=True)
        fixed = run.move(2,0,-1,action='align',generation=1)
        self.assertEqual(fixed['result']['traction'], pair('0/1','6/1'))
        run.clear(fixed['references'], 'DRIVE')
        run.resume()
        self.assertEqual(run.move(3,-1,0)['result']['skew'], '1/1')
        run.move(4,-1,-1)
        self.assertEqual(run.snapshot()['position'], pair(0,1))
        self.assertEqual(run.snapshot()['orders']['travel']['status'], 'ACTIVE')
        run.move(5,-1,-1,code=3)
        run.move(5,0,-1)
        self.assertEqual(run.snapshot()['rail_state'], 'AT_END')
        self.assertEqual(len(run.snapshot()['segments']), 5)

    def test_membrane_unknown_zero_inventory_and_late_observation(self):
        config = joint_setup()
        run = Handover(self.store, 'mem')
        run.send('membrane.setup', **{k:config[k] for k in ('membrane_config','temperatures','water')})
        hot = run.send('membrane.temperature', evidence=True, observation=1, temperatures=zones(120,None))
        self.assertEqual(hot['result']['1']['tension'], '0/1')
        self.assertIsNone(hot['result']['1']['sag'])
        self.assertEqual(hot['result']['1']['reasons'], ['UNKNOWN','SLACK'])
        self.assertIsNone(hot['result']['2']['tension'])
        run.send('membrane.observe-water', evidence=True, observation=1, water=zones(4,0))
        warm = run.send('membrane.temperature', evidence=True, observation=3, temperatures=zones(40,40))
        self.assert_error(run, 4, 'LATE_OBSERVATION', 'membrane.temperature', evidence=True,
                          observation=2, temperatures=zones(20,20))
        self.assertEqual(warm['result']['1']['sag'], '3/4')
        run.clear(warm['references'], 'SLACK', action='membrane.clear')
        self.assertFalse(run.snapshot()['open'])

    def test_identity_versions_gaps_and_unknown_weather(self):
        run = self.fresh()
        run.start()
        run.move(2,code=3)
        run.tick(1,wind=None)
        self.assertEqual(run.snapshot()['rail_state'], 'PARKED')
        run.resume(3)
        run.tick(2)
        self.assertEqual(run.snapshot()['orders']['travel']['status'], 'SUSPENDED')
        run.resume()
        req = dict(case_id=run.name, command_id='explicit', expected_version=run.version,
                   data=dict(order_id='travel', segment=1, delta=pair(1,1)))
        receipt = self.store.command('rail.step', req)
        self.assertEqual(self.store.command('rail.step', req), receipt)
        alias = dict(req, command_id='alias', expected_version=0,
                     data=dict(req['data'], delta=pair('1.00','1.0')))
        self.assertEqual(self.store.command('rail.step', alias), receipt)
        alias['data']['delta']['L'] = 0
        with self.assertRaisesRegex(Error, 'COMMAND_CONFLICT'):
            self.store.command('rail.step', alias)
        with self.assertRaisesRegex(Error, 'FACT_CONFLICT'):
            self.store.command('rail.step', dict(alias, command_id='different'))
        with self.assertRaisesRegex(Error, 'VERSION_CONFLICT'):
            self.store.command('rail.step', dict(alias, command_id='stale', data=dict(alias['data'], segment=2)))
        self.assertEqual(len(run.snapshot()['segments']), 1)

    def test_wet_load_traction_and_membrane_decisions_independent(self):
        config = joint_setup()
        config['water'] = zones(6,0)
        config['rail_config']['drive_limit']['L'] = 10
        run = Handover(self.store, 'wet')
        run.send('storm.setup', **config)
        self.assertEqual(membrane.current(run.snapshot())['1']['state'], 'OK')
        run.start()
        trial = run.move(1,code=3)
        self.assertFalse(trial['loads']['overloaded'])
        self.assertEqual(trial['traction']['L'],'21/2')
        run.send('membrane.temperature', evidence=True, observation=1, temperatures=zones(45,45))
        self.assertEqual(membrane.current(run.snapshot())['1']['state'], 'SLACK')
        self.assertFalse(rail.loads(run.snapshot())['overloaded'])

    def test_concurrent_tick_rollback_retry_and_tampered_projection(self):
        run = self.fresh()
        run.start()
        request = dict(case_id=run.name, command_id='rollback', expected_version=run.version,
                       data=dict(beat=1, wind=2, rain=zones(20,0), source_id='test', evidence_id='before-crash'))
        def crash(point):
            if point == 'water_written':
                raise sqlite3.OperationalError('injected before rail projection')
        with Store(self.path, crash) as broken:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'injected'):
                broken.command('storm.tick', request)
        self.reopen(run)
        state = run.snapshot()
        self.assertEqual((state['beat'],state['rail_state'],state['ledger'],state['open']), (0,'TRAVELLING',{},{}))
        self.assertIsNone(self.store.db.execute('SELECT id FROM receipts WHERE id=?', ('rollback',)).fetchone())
        self.assertEqual(self.store.command('storm.tick', request)['code'], 0)
        self.assertEqual(run.snapshot()['rail_state'], 'PARKED')
        rendezvous = Barrier(2)
        responses = []
        def compete(index):
            with Store(self.path) as contender:
                tick = dict(case_id=run.name, command_id=f'compete-{index}', expected_version=3,
                            data=dict(beat=2, wind=2, rain=zones(index,0), source_id='test', evidence_id=f'e-{index}'))
                rendezvous.wait(timeout=5)
                try:
                    responses.append(contender.command('storm.tick', tick)['code'])
                except Error as error:
                    responses.append(error.code)
        threads = [Thread(target=compete, args=(index,)) for index in (1,2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(6)
        self.assertEqual(sorted(responses), [0,4])
        self.assertEqual(len(run.snapshot()['ledger']), 2)
        self.assertEqual(audit.audit(self.store, run.name)['differences'], [])
        self.store.db.execute("UPDATE rail SET value='\"TRAVELLING\"' WHERE field='rail_state'")
        report = audit.audit(self.store, run.name)
        self.assertEqual(report['code'], 3)
        self.assertIn('rail/rail_state/', {d['path'] for d in report['differences']})

    def test_peak_only_generation_and_atomic_clear(self):
        run = self.fresh()
        first = run.tick(1,9)
        self.assertEqual(first['incident_reasons'], ['SAG_PEAK'])
        self.assertEqual(first['result']['zones']['1']['sag'], '23/25')
        self.assertEqual(first['result']['zones']['1']['peak'], '11/10')
        run.send('storm.service', evidence=True, gutter='0.8', zones=zones('7.2',0),
                 incidents={'SAG_PEAK':1})
        self.assertEqual(membrane.current(run.snapshot())['1']['state'], 'OK')
        run.send('storm.clear', code=3, evidence=True,
                 incidents={'SAG_PEAK': dict(generation=1, reference=first['references']['SAG_PEAK'])})
        fresh = run.tick(2)
        self.assert_error(run, 4, 'INCIDENT_GENERATION', 'storm.clear', evidence=True, incidents={
            'SAG_PEAK': dict(generation=1, reference=fresh['references']['SAG_PEAK']),
            'OVERFLOW': dict(generation=1, reference=fresh['references']['OVERFLOW'])})
        self.assertIn('SAG_PEAK', run.snapshot()['open'])
        run.clear(fresh['references'], 'SAG_PEAK')
        run.tick(3,9)
        state = run.snapshot()
        self.assertEqual(state['open']['SAG_PEAK']['generation'], 2)
        self.assertEqual(len(state['incidents']['SAG_PEAK']), 2)
        self.assertTrue(storm.balance(state)['balanced'])
        self.assertEqual(audit.audit(self.store, run.name)['code'], 0)

    def test_locking_above_move_limit_and_unknown_weather(self):
        run = self.fresh(position=10)
        run.tick(1, wind=None)
        denied = run.send('rail.lock', code=3)
        self.assertIsNone(denied['locks']['L']['demand'])
        run.tick(2, wind=3)
        result = run.send('rail.lock')['result']
        self.assertEqual(result['locks']['L'], dict(demand='15/1', excess='0/1'))
        run.send('rail.unlock', code=3)
        run.tick(3, wind=None)
        self.assertEqual(run.snapshot()['lock'], 'ENGAGED')
        self.assertEqual(rail.lock_loads(run.snapshot())['R'], dict(demand=None, excess=None))

    def test_demo_idempotent_and_strict_input(self):
        first = dump(demo(self.store))
        self.assertEqual(first, dump(demo(self.store)))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM facts').fetchone()[0], 32)
        for bad in ('{"x":true,"x":false}', '{"x":1e3}', '{"x":1.0}', '{"x":NaN}'):
            with self.assertRaises(Error):
                read(bad)
        self.store.db.execute('PRAGMA user_version=99')
        with self.assertRaisesRegex(Error, 'SCHEMA_VERSION'):
            self.store.init()


SYNC = 'L:1111;R:1111'
STAGGER = 'L:2200;R:0022'


class SharedPowerTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'roof.sqlite'
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.store.init()

    def fresh(self, name, position=6, shared_power=12, **kwargs):
        run = Handover(self.store, name)
        run.send('storm.setup', **joint_setup(position, shared_power=shared_power, **kwargs))
        return run

    def assert_reject(self, run, reason, action, **data):
        # Drive the store directly so the full rejected receipt is available,
        # including its business reasons and diagnostic quantities.
        run.index += 1
        envelope = dict(case_id=run.name, command_id=f'{run.name}:reject:{run.index}',
                        expected_version=run.version, data=data)
        receipt = run.store.command(action, envelope)
        self.assertEqual(receipt['decision'], 'REJECTED')
        self.assertEqual(receipt['code'], 3)
        self.assertIn(reason, receipt['reasons'])
        return receipt

    @staticmethod
    def fq(value):
        """Accepted receipts round-trip through JSON, so Fractions arrive as n/d strings."""
        if isinstance(value, dict):
            return {key: SharedPowerTests.fq(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [SharedPowerTests.fq(item) for item in value]
        fraction = Fraction(value)
        return f'{fraction.numerator}/{fraction.denominator}'

    @staticmethod
    def decimal_wire(position):
        """Locate positions use the strict decimal wire format, never n/d text."""
        return {side: str(float(Fraction(value))) for side, value in position.items()}

    def call_cli(self, *args, code=0):
        result = subprocess.run(
            [sys.executable or shutil.which('python3') or str(Path('/proc/self/exe').resolve()),
             '-B', '-m', 'rooflab', '--db', str(self.path), *args],
            cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def fixture(self, domain, verb, name, code=0):
        return self.call_cli(domain, verb, str(ROOT / 'fixtures' / (name + '.json')), code=code)

    def test_query_ranks_schedules_and_consumes_no_segment(self):
        run = self.fresh('query')
        run.start()
        before = run.version
        result = run.schedules(1, 1)
        # The read-only query returns live Fractions and leaves the case
        # version and segment ledger untouched.
        self.assertEqual(run.version, before)
        self.assertEqual(run.snapshot()['segments'], {})
        self.assertEqual(result['shared_power'], Fraction(12))
        self.assertEqual(result['recommended'], SYNC)
        self.assertEqual(result['basis'], ('CORRECTION_WINDOW_FIRST', 'PEAK_POWER_SECOND'))
        by_token = {plan['schedule']: plan for plan in result['schedules']}
        self.assertEqual(by_token[SYNC]['peak_power'], Fraction(12))
        self.assertEqual(by_token[SYNC]['correction_window'], Fraction(0))
        self.assertEqual(by_token[STAGGER]['peak_power'], Fraction(8))
        self.assertEqual(by_token[STAGGER]['correction_window'], Fraction(1))
        # Default basis: smallest outage correction window wins even though its
        # peak power is higher; the lower-peak alternative stays submittable.
        self.assertLess(by_token[SYNC]['correction_window'], by_token[STAGGER]['correction_window'])

    def test_named_schedule_step_delivers_requested_displacement(self):
        run = self.fresh('step')
        run.start()
        receipt = run.shared_move(1, STAGGER)['result']
        self.assertEqual(receipt['schedule'], STAGGER)
        self.assertEqual(receipt['position'], self.fq(pair(7, 7)))
        self.assertEqual(receipt['peak_power'], self.fq(8))
        self.assertEqual(len(receipt['slots']), 4)
        self.assertEqual(run.snapshot()['orders']['travel']['last_segment'], 1)
        self.assertFalse(audit.audit(self.store, 'step')['differences'])

    def test_plain_step_cannot_bypass_shared_supply(self):
        run = self.fresh('plain')
        run.start()
        self.assert_reject(run, 'SCHEDULE_REQUIRED', 'rail.step',
                           order_id='travel', segment=1, delta=pair(1, 1))
        self.assertEqual(run.snapshot()['segments'], {})
        # A schedule whose slot power exceeds the common feed is refused too.
        low = self.fresh('low', shared_power=10)
        low.start()
        self.assert_reject(low, 'SHARED_POWER', 'rail.step', order_id='travel',
                           segment=1, delta=pair(1, 1), schedule=SYNC)

    def test_parallel_outage_reports_from_one_opening_balance_or_align(self):
        for name, token, expect in ((SYNC, SYNC, pair(Fraction(13, 2), Fraction(13, 2))),
                                    (STAGGER, STAGGER, pair(Fraction(7), Fraction(6)))):
            run = self.fresh(name)
            run.start()
            cut = run.shared_move(1, token, action='interrupt', evidence=True,
                                  cut_time='0.5', actual=None)['result']
            self.assertEqual(cut['cut_time'], self.fq(Fraction(1, 2)))
            self.assertEqual(cut['position'], self.fq(expect))
            self.assertEqual(run.snapshot()['orders']['travel']['status'], 'SUSPENDED')
            locate = run.send('rail.locate', evidence=True, generation=1,
                              position=self.decimal_wire(cut['position']), repaired=True)
            if token == STAGGER:
                # The lagging side must be realigned before travel can resume.
                fixed = run.move(2, 0, 1, action='align', generation=1)
                self.assertEqual(fixed['result']['traction'], self.fq(pair(0, 6)))
                run.clear(fixed['references'], 'DRIVE', action='rail.clear')
            else:
                # An aligned outage is closed straight through locate + review.
                self.assertEqual(locate['position'], self.fq(expect))
                run.clear(run.snapshot()['references'], 'DRIVE', action='rail.clear')
            run.resume()
            state = run.snapshot()
            self.assertEqual(len(state['incidents']['DRIVE']), 1)
            self.assertNotIn('DRIVE', state['open'])
            facts_before = self.store.db.execute(
                'SELECT COUNT(*) FROM facts WHERE case_id=?', (name,)).fetchone()[0]
            # Redelivery of the accepted outage receipt adds neither a segment
            # nor another incident generation.
            original = next(request for request in run.requests if request[0] == 'rail.interrupt')
            again = self.store.command(*original)
            alias = self.store.command('rail.interrupt',
                                       dict(original[1], command_id=f'{name}-redeliver'))
            self.assertEqual(again['commit'], alias['commit'])
            self.assertEqual(self.store.db.execute(
                'SELECT COUNT(*) FROM facts WHERE case_id=?', (name,)).fetchone()[0], facts_before)
            self.assertEqual(len(state['incidents']['DRIVE']), 1)
            self.assertFalse(audit.audit(self.store, name)['differences'])

    def test_outage_may_fall_inside_a_slot_and_conflicts_reject_whole_report(self):
        run = self.fresh('inslot')
        run.start()
        cut = run.shared_move(1, STAGGER, action='interrupt', evidence=True,
                              cut_time='0.125', actual=None)['result']
        self.assertEqual(cut['position'], self.fq(pair(Fraction(25, 4), 6)))
        self.assertEqual(cut['actual'], self.fq(pair(Fraction(1, 4), 0)))
        # A measured displacement incompatible with the named prefix rejects
        # everything: position, segment number and incidents stay unchanged.
        other = self.fresh('conflict')
        other.start()
        version = other.version
        receipt = self.assert_reject(
            other, 'ACTUAL_PREFIX_CONFLICT', 'rail.interrupt', order_id='travel', segment=1,
            delta=pair(1, 1), schedule=SYNC, source_id='exercise', evidence_id='conflict-e',
            cut_time='0.5', actual=pair(1, 0))
        self.assertEqual(receipt['quantities']['prefix'], self.fq(pair(Fraction(1, 2), Fraction(1, 2))))
        self.assertEqual(other.version, version)
        self.assertEqual(other.snapshot()['segments'], {})
        self.assertNotIn('DRIVE', other.snapshot()['open'])

    def test_asymmetric_request_feasible_and_slow_zone_cap_infeasible(self):
        run = self.fresh('asym', position=4)
        run.start()
        result = run.schedules('1.5', 1)
        self.assertTrue(result['schedules'])
        # The textbook arrangement: sync at 2 m/s for half a second, then the
        # left side alone for one slot, then one idle slot.
        textbook = 'L:2220;R:2200'
        self.assertIn(textbook, {plan['schedule'] for plan in result['schedules']})
        token = result['recommended']
        receipt = run.shared_move(1, token, left='1.5', right=1)['result']
        self.assertEqual(receipt['position'], self.fq(pair(Fraction(11, 2), 5)))

    def test_textbook_asymmetric_token_submits_to_expected_endpoint(self):
        run = self.fresh('textbook', position=4)
        run.start()
        textbook = 'L:2220;R:2200'
        receipt = run.shared_move(1, textbook, left='1.5', right=1)['result']
        self.assertEqual(receipt['schedule'], textbook)
        self.assertEqual(receipt['position'], self.fq(pair(Fraction(11, 2), 5)))
        self.assertEqual(receipt['slots'][0]['speeds'], pair(2, 2))
        self.assertEqual(receipt['slots'][2]['speeds'], pair(2, 0))
        self.assertEqual(receipt['slots'][3]['speeds'], pair(0, 0))
        self.assertFalse(audit.audit(self.store, 'textbook')['differences'])
        # Both sides must reach the closed slow-zone boundary at 8 m, which
        # forces a full second at <=1 m/s fully overlapped, over the 10 kN cap.
        blocked = self.fresh('blocked', position=7, shared_power=10)
        blocked.start()
        self.assertEqual(blocked.schedules(1, 1)['schedules'], [])
        self.assertIsNone(blocked.schedules(1, 1)['recommended'])

    def test_wet_reactions_reprice_the_schedule_while_earlier_facts_stand(self):
        run = self.fresh('wet', position=5, gutter_capacity=10)
        run.start()
        run.shared_move(1, run.schedules(1, 1)['recommended'])
        self.assertEqual(run.snapshot()['position'], pair(Fraction(6), Fraction(6)))
        run.tick(1, 4, 0, 2)
        state = run.snapshot()
        self.assertEqual(state['water']['1'], Fraction(6, 5))
        self.assertEqual(rail.loads(state)['reactions'],
                         pair(Fraction(69, 10), Fraction(63, 10)))
        self.assertEqual(rail.gates(state), [])
        # The dry-era synchronous schedule now peaks at 13.2 kN and disappears
        # from the feasible set; submitting it by name is rejected.
        wet = run.schedules(1, 1)
        self.assertNotIn(SYNC, {plan['schedule'] for plan in wet['schedules']})
        version = run.version
        self.assert_reject(run, 'SHARED_POWER', 'rail.step', order_id='travel', segment=2,
                           delta=pair(1, 1), schedule=SYNC)
        self.assertEqual(run.version, version)
        self.assertEqual(len(run.snapshot()['segments']), 1)
        self.assertEqual(storm.latest_tick(run.snapshot())['beat'], 1)
        # A freshly queried staggered schedule still completes the segment.
        receipt = run.shared_move(2, wet['recommended'])['result']
        self.assertEqual(receipt['position'], self.fq(pair(7, 7)))
        self.assertLessEqual(Fraction(receipt['peak_power']), Fraction(12))
        self.assertFalse(audit.audit(self.store, 'wet')['differences'])

    def test_schedule_identity_is_pinned_and_cannot_be_silently_swapped(self):
        run = self.fresh('pin')
        run.start()
        # Naming a token whose speeds do not cover the requested delta is a
        # mismatch rejection rather than a quiet substitution.
        self.assert_reject(run, 'SCHEDULE_DELTA_MISMATCH', 'rail.step', order_id='travel',
                           segment=1, delta=pair(1, 0), schedule=STAGGER)
        self.assertEqual(run.snapshot()['segments'], {})
        # The outage proof records the named token, so two different tokens can
        # never be made to point at the same stored half-second position.
        first = run.shared_move(1, SYNC, action='interrupt', evidence=True,
                                cut_time='0.5', actual=None)['result']
        self.assertEqual(first['position'], self.fq(pair(Fraction(13, 2), Fraction(13, 2))))
        self.assertEqual(first['schedule'], SYNC)

    def test_legacy_benches_and_unconfigured_joint_keep_old_path(self):
        # Plain joint bench without shared supply: query refused, plain step works.
        run = Handover(self.store, 'legacy-joint')
        run.send('storm.setup', **joint_setup(6))
        run.start()
        with self.assertRaisesRegex(Error, 'SHARED_POWER_NOT_CONFIGURED'):
            run.schedules(1, 1)
        receipt = run.move(1)['result']
        self.assertEqual(receipt['position'], self.fq(pair(7, 7)))
        self.assertNotIn('schedule', receipt)

    def test_cli_schedule_query_and_step_fixtures(self):
        for name in ('joint-shared', 'joint-shared-start'):
            verb, fixture = ('storm', 'setup') if name == 'joint-shared' else ('rail', 'start')
            self.fixture(verb, fixture, name)
        query = self.call_cli('rail', 'schedule', str(ROOT / 'fixtures' / 'joint-shared-query.json'))
        self.assertEqual(query['decision'], 'QUERIED')
        self.assertEqual(query['recommended'], SYNC)
        self.assertEqual(self.call_cli('rail', 'query', 'joint-shared')['version'], 2)
        step = self.fixture('rail', 'step', 'joint-shared-step')['quantities']['result']
        self.assertEqual(step['position'], pair('7/1', '7/1'))
        self.assertEqual(step['schedule'], STAGGER)
        self.assertEqual(self.call_cli('audit', 'joint-shared')['differences'], [])
        # Schedule fields are rejected at the wire on a pure rail-only bench,
        # which keeps the strict three-field step schema.
        self.fixture('rail', 'setup', 'rail')
        self.fixture('rail', 'start', 'rail-start')
        refusal = self.fixture('rail', 'step', 'rail-schedule-step', code=2)
        self.assertEqual(refusal['reasons'], ['INVALID_FIELDS'])
