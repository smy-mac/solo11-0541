import json
from pathlib import Path
import sqlite3
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest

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
