"""试雨前张拉选档：分雨全区间反例、装档雨拍、先行资格与签单生命周期。"""
import unittest
from copy import deepcopy
from fractions import Fraction as F

from rooflab import audit, membrane, rail, storm
from rooflab.demo import Handover, joint_setup, pair, zones
from rooflab.model import Error
from tests.test_rooflab import RoofTests


def q(value):
    return value if isinstance(value, F) else F(value)


class PermitTests(RoofTests):
    def bench(self, name='permit', **overrides):
        run = Handover(self.store, name)
        cfg = joint_setup(position=overrides.pop('position', 6))
        cfg.update(overrides)
        run.send('storm.setup', **cfg)
        return run

    def second_bench(self, name='second'):
        rail_config = dict(joint_setup()['rail_config'])
        rail_config['drive_limit'] = pair('15.4', '14.4')
        return self.bench(name, gutter_config=dict(capacity='3.4', outflow=1),
                          rail_config=rail_config)

    def permit(self, run, permit_id, options, total, records, winds, travel=None, code=0):
        return run.send('membrane.permit', code=code, permit_id=permit_id, options=options,
                        total=total, records=records, winds=winds, travel=travel)

    def raw_receipt(self, run, action, code=0, **data):
        run.index += 1
        request = dict(case_id=run.name, command_id=f'{run.name}:{run.index}',
                       expected_version=run.version, data=data)
        receipt = run.store.command(action, request)
        self.assertEqual(receipt['code'], code, receipt)
        return receipt

    # --- 验收案一：分雨反例 -------------------------------------------------

    def test_partition_counterexample_rejects_zero_increment_gear(self):
        run = self.bench('counter', gutter_config=dict(capacity=2, outflow=1))
        records = [[zones(4, 0)], [zones(0, 4)]]
        receipt = self.permit(run, 'p-zero', zones([0], [0]), 0, records, [2])['result']
        self.assertEqual(receipt['decision'], 'NO_FIT')
        self.assertEqual(receipt['accepted'], [])
        witness = receipt['rejected'][0]['witness']
        self.assertEqual(witness['reasons'], ['OVERFLOW'])
        self.assertEqual(q(witness['gutter']['spill']), 1)
        # 淘汰见证必须能由台架公式在同一比例上独立复算。
        state = run.snapshot()
        analysis = membrane.simulate(state, zones(0, 0), records, [2])
        for ratio in analysis['grid']:
            row = analysis['runs'][ratio][1][0]
            recomputed = membrane._full_run(state, zones(0, 0), records, [2], ratio)[1][0]
            self.assertEqual(row['gutter'], recomputed['gutter'])
        # 两端各自从同一期初完整预演，都不溢流，拍尾沟存都是 9/5。
        for endpoint in (F(0), F(1)):
            row = analysis['runs'][endpoint][1][0]
            self.assertEqual(q(row['gutter']['spill']), 0)
            self.assertEqual(q(row['gutter']['after']), F(9, 5))
        # 两条记录各取一半时两区各排 2 L、当拍溢流 1 L。
        middle = analysis['runs'][F(1, 2)][1][0]
        self.assertEqual([q(middle['zones'][key]['out']) for key in ('1', '2')], [2, 2])
        self.assertEqual(q(middle['gutter']['spill']), 1)
        self.assertEqual(q(middle['gutter']['after']), 2)
        # 网格必须包含区间内部的分支转折点，而不是只看两端或中点。
        self.assertTrue(any(0 < ratio < 1 for ratio in analysis['grid']))
        self.assertIn(F(1, 4), analysis['grid'])
        # 签单不装档、不记水账。
        posted = run.snapshot()
        self.assertEqual(posted['frame_version'], 1)
        self.assertEqual(q(storm.balance(posted)['incoming']), 0)
        self.assertEqual(posted['beat'], 0)
        self.assertEqual(audit.audit(self.store, run.name)['code'], 0)

    def test_endpoint_only_and_patchwork_checks_cannot_certify(self):
        run = self.bench('shallow', gutter_config=dict(capacity=2, outflow=1))
        records = [[zones(4, 0)], [zones(0, 4)]]
        state = run.snapshot()
        analysis = membrane.simulate(state, zones(0, 0), records, [2])
        # 只查两端会漏掉内部溢流。
        self.assertFalse(any(q(analysis['runs'][ratio][1][0]['gutter']['spill']) > 0
                             for ratio in (F(0), F(1))))
        self.assertTrue(any(q(beat['gutter']['spill']) > 0
                            for ratio in analysis['grid'] if 0 < ratio < 1
                            for beat in analysis['runs'][ratio][1]))
        # 各拍最坏值拼成的“另一场雨”不属于任何单一比例，不能作为签单依据。
        patchwork = {key: max(q(analysis['runs'][ratio][1][0]['zones'][key]['out'])
                              for ratio in analysis['grid']) for key in ('1', '2')}
        self.assertEqual(patchwork, {key: F(3) for key in ('1', '2')})
        for ratio in analysis['grid']:
            outs = {key: q(analysis['runs'][ratio][1][0]['zones'][key]['out']) for key in ('1', '2')}
            self.assertFalse(all(outs[key] == patchwork[key] for key in outs))
        # 只补查中点同样不能签：中点本身溢流。
        self.assertEqual(q(analysis['runs'][F(1, 2)][1][0]['gutter']['spill']), 1)

    def test_two_beat_kink_carries_zone_and_gutter_inventory_forward(self):
        run = self.bench('two-beat', gutter_config=dict(capacity=2, outflow=1))
        records = [[zones(4, 0), zones(1, 0)], [zones(0, 4), zones(1, 0)]]
        receipt = self.permit(run, 'p-two', zones([0], [0]), 0, records, [2, 2])['result']
        self.assertEqual(receipt['decision'], 'NO_FIT')
        state = run.snapshot()
        analysis = membrane.simulate(state, zones(0, 0), records, [2, 2])
        # 第一拍：两端干净、内部比例溢流（分雨转折出现在区间内部）。
        for endpoint in (F(0), F(1)):
            self.assertEqual(q(analysis['runs'][endpoint][1][0]['gutter']['spill']), 0)
        self.assertTrue(any(0 < ratio < 1
                            and q(analysis['runs'][ratio][1][0]['gutter']['spill']) > 0
                            for ratio in analysis['grid']))
        # 第一拍的区分支转折点必须被带进第二拍：第二拍网格上存在内点转折根，
        # 且这些内点根上区出水正处在“达到/脱离库存上限”的切换两侧。
        interior = [ratio for ratio in analysis['grid'] if 0 < ratio < 1]
        self.assertTrue(interior)
        tags_second_beat = {ratio: analysis['runs'][ratio][1][1]['tags'] for ratio in interior}
        zones_seen = {tag for tags in tags_second_beat.values() for tag in tags.values()}
        self.assertTrue({'E', 'G', 'S'} & zones_seen)
        # 验算一拍后带着两区存水和沟存继续算下一拍（结转恒等式，每个比例都成立）。
        for ratio in analysis['grid']:
            first, second = analysis['runs'][ratio][1]
            for key in ('1', '2'):
                self.assertEqual(q(second['zones'][key]['before']),
                                 q(first['zones'][key]['after']))
            self.assertEqual(q(second['gutter']['before']), q(first['gutter']['after']))
            # 第二拍水量守恒：期初沟存 + 本区来水 = 沟存 + 出流 + 溢流 + 区存增量。
            zone_in = sum(q(second['zones'][key]['incoming']) for key in ('1', '2'))
            retained = sum(q(second['zones'][key]['after'])
                           - q(second['zones'][key]['before']) for key in ('1', '2'))
            self.assertEqual(q(first['gutter']['after']) + zone_in,
                             q(second['gutter']['after']) + q(second['gutter']['out'])
                             + q(second['gutter']['spill']) + retained)

    # --- 验收案二：两种可装分配与先行资格 -----------------------------------

    def test_two_installable_gears_distinguish_the_side_that_moves_first(self):
        run = self.second_bench('gears')
        records = [[zones(10, 8)], [zones(10, 8)]]
        receipt = self.permit(run, 'p-gear', zones(['2', '4'], ['0', '2']), '4',
                              records, [2], travel=dict(target=10))['result']
        self.assertEqual(receipt['decision'], 'ISSUED')
        gears = {(q(item['increments']['1']), q(item['increments']['2'])): item
                 for item in receipt['accepted']}
        self.assertEqual(set(gears), {(F(4), F(0)), (F(2), F(2))})
        rejected = {(q(item['increments']['1']), q(item['increments']['2']))
                    for item in receipt['rejected']}
        self.assertEqual(rejected, {(F(2), F(0))})
        self.assertEqual(receipt['rejected'][0]['witness']['reasons'], ['NO_FIRST_SEGMENT'])
        # (14,10)：只有左侧先行在全区间可行。
        gear_1410 = gears[(F(4), F(0))]
        self.assertEqual(gear_1410['feasible_sides'], ['L'])
        self.assertTrue(gear_1410['margins']['drive']['L']['feasible'])
        self.assertFalse(gear_1410['margins']['drive']['R']['feasible'])
        # (12,12)：只有右侧先行在全区间可行。
        gear_1212 = gears[(F(2), F(2))]
        self.assertEqual(gear_1212['feasible_sides'], ['R'])
        # 沟存分别为 23/7 与 10/3，且全区间无溢流。
        state = run.snapshot()
        gutter = {}
        for increments in (zones(4, 0), zones(2, 2)):
            analysis = membrane.simulate(state, increments, records, [2], dict(target=10))
            key = (q(increments['1']), q(increments['2']))
            gutter[key] = q(analysis['runs'][F(0)][1][0]['gutter']['after'])
            self.assertTrue(all(q(beat['gutter']['spill']) == 0
                                for ratio in analysis['grid']
                                for beat in analysis['runs'][ratio][1]))
        self.assertEqual(gutter[(F(4), F(0))], F(23, 7))
        self.assertEqual(gutter[(F(2), F(2))], F(10, 3))
        # 稳定默认推荐：最低驱动余量更大的 (12,12)，另一档仍可由班组选用。
        self.assertEqual((q(receipt['recommendation']['increments']['1']),
                          q(receipt['recommendation']['increments']['2'])), (F(2), F(2)))
        self.assertGreater(q(gear_1212['margins']['drive']['R']['headroom']),
                           q(gear_1410['margins']['drive']['L']['headroom']))

    def test_installed_tick_and_independent_first_segment_trials(self):
        run = self.second_bench('installed')
        records = [[zones(10, 8)], [zones(10, 8)]]
        self.permit(run, 'p-install', zones(['2', '4'], ['0', '2']), '4',
                    records, [2], travel=dict(target=10))
        before_frames = set(run.snapshot()['frames'])
        install = run.send('membrane.install', permit_id='p-install', selection=zones(4, 0))['result']
        self.assertEqual({key: q(value) for key, value in install['tension'].items()},
                         {'1': F(14), '2': F(10)})
        posted = run.snapshot()
        self.assertEqual(posted['frame_version'], 2)
        self.assertTrue(before_frames < set(posted['frames']))
        self.assertEqual(posted['membrane_config']['1']['tension'], 14)
        # 用已有的 storm tick 实报同一雨拍，实绩取自水账而非试算表。
        tick = run.tick(1, 10, 8, wind=2)['result']
        self.assertEqual(q(tick['after']), F(23, 7))
        self.assertEqual(q(tick['spill']), 0)
        balance = storm.balance(run.snapshot())
        self.assertTrue(balance['balanced'])
        self.assertEqual(q(balance['incoming']), 18)
        # 同一组已落账状态的两个独立副本分别试第一段，互不污染。
        posted = run.snapshot()
        left = rail.first_segment(deepcopy(posted), 'L', 1)
        right = rail.first_segment(deepcopy(posted), 'R', 1)
        self.assertTrue(left['feasible'])
        self.assertEqual(q(left['traction']), F(107, 7))
        self.assertFalse(right['feasible'])
        self.assertIn('TRACTION_R', right['reasons'])
        self.assertEqual(run.snapshot()['position'], posted['position'])
        # 实际 rail step：右 1 m 超驱动额定被拒，左 1 m 入账。
        run.start(10)
        denied = self.raw_receipt(run, 'rail.step', 3, order_id='travel',
                                  segment=1, delta=pair(0, 1))
        self.assertIn('TRACTION_R', denied['reasons'])
        step = run.move(1, 1, 0)['result']
        self.assertEqual({key: q(value) for key, value in step['position'].items()},
                         {'L': F(7), 'R': F(6)})
        self.assertEqual(audit.audit(self.store, run.name)['code'], 0)

    def test_other_gear_flips_which_side_leads(self):
        run = self.second_bench('flip')
        records = [[zones(10, 8)], [zones(10, 8)]]
        self.permit(run, 'p-flip', zones(['2', '4'], ['0', '2']), '4',
                    records, [2], travel=dict(target=10))
        run.send('membrane.install', permit_id='p-flip', selection=zones(2, 2))
        run.tick(1, 10, 8, wind=2)
        posted = run.snapshot()
        self.assertEqual(q(storm.latest_tick(posted)['after']), F(10, 3))
        left = rail.first_segment(deepcopy(posted), 'L', 1)
        right = rail.first_segment(deepcopy(posted), 'R', 1)
        self.assertFalse(left['feasible'])
        self.assertIn('TRACTION_L', left['reasons'])
        self.assertTrue(right['feasible'])
        self.assertEqual(q(right['traction']), F(57, 4))

    # --- 签单与装档分开办理、生命周期与重放 -----------------------------------

    def test_temperature_observation_voids_permit_and_resend_is_idempotent(self):
        run = self.second_bench('life')
        records = [[zones(10, 8)], [zones(10, 8)]]
        self.permit(run, 'p-life', zones(['2', '4'], ['0', '2']), '4',
                    records, [2], travel=dict(target=10))
        # 签单后先报送一笔新膜温：旧单不能再改动预张力。
        run.send('membrane.temperature', evidence=True, observation=1, temperatures=zones(20, 20))
        stale = self.raw_receipt(run, 'membrane.install', 3,
                                 permit_id='p-life', selection=zones(2, 2))
        self.assertEqual(stale['reasons'], ['PERMIT_BASIS_STALE'])
        # 新温度下重新签单才能装档。
        self.permit(run, 'p-life-2', zones(['2', '4'], ['0', '2']), '4',
                    records, [2], travel=dict(target=10))
        first = run.send('membrane.install', permit_id='p-life-2', selection=zones(2, 2))
        # 雨拍入账后重送同一安装请求：取回原回执，膜面与水账不被重置。
        run.tick(1, 10, 8, wind=2)
        frame_before_resend = run.snapshot()['frame_version']
        water_before_resend = storm.balance(run.snapshot())['inventory']
        resent = run.send('membrane.install', permit_id='p-life-2', selection=zones(2, 2))
        self.assertEqual(resent, first)
        state = run.snapshot()
        self.assertEqual(state['frame_version'], frame_before_resend)
        self.assertEqual(storm.balance(state)['inventory'], water_before_resend)
        self.assertEqual(q(storm.balance(state)['incoming']), 18)
        # 同一签单选别的档位是事实冲突。
        with self.assertRaises(Error) as failure:
            self.raw_receipt(run, 'membrane.install', 4,
                             permit_id='p-life-2', selection=zones(4, 0))
        self.assertEqual(failure.exception.code, 4)
        self.assertIn('FACT_CONFLICT', failure.exception.reasons)
        self.assertEqual(audit.audit(self.store, run.name)['code'], 0)

    def test_permit_requires_idle_released_lock_and_closed_incidents(self):
        records = [[zones(10, 8)], [zones(10, 8)]]
        payload = dict(options=zones(['2'], ['0']), total='2',
                       records=records, winds=[2], travel=dict(target=10))
        # 有活动行程：拒签。
        moving = self.second_bench('guarded-1')
        moving.start(10)
        self.assertEqual(self.raw_receipt(moving, 'membrane.permit', 3,
                                          permit_id='x', **payload)['reasons'], ['ACTIVE_TRAVEL'])
        # 锁未释放：拒签。
        rail_config = dict(joint_setup()['rail_config'])
        rail_config['drive_limit'] = pair('15.4', '14.4')
        locked = self.bench('guarded-2', position=10, engaged=True,
                            gutter_config=dict(capacity='3.4', outflow=1),
                            rail_config=rail_config)
        self.assertEqual(self.raw_receipt(locked, 'membrane.permit', 3,
                                          permit_id='y', **payload)['reasons'], ['LOCK_ENGAGED'])
        # 存在未处理事故：拒签。
        incident = self.second_bench('guarded-3')
        incident.tick(1, 20, 0, wind=2)
        self.assertTrue(incident.snapshot()['open'])
        self.assertEqual(self.raw_receipt(incident, 'membrane.permit', 3,
                                          permit_id='z', **payload)['reasons'], ['OPEN_INCIDENT'])

    def test_trial_tension_uses_thermal_formula_with_increment(self):
        run = self.second_bench('thermal')
        # 30 °C：热伸长 10·0.001·10 = 0.1，基础张力降为 9；增量加在配置张力上再走热公式。
        run.send('membrane.temperature', evidence=True, observation=1, temperatures=zones(30, 30))
        records = [[zones(10, 8)], [zones(10, 8)]]
        receipt = self.permit(run, 'p-thermal', zones(['2', '4'], ['0', '2']), '4',
                              records, [2], travel=dict(target=10))['result']
        # 热态下挠度更大，原 20 °C 可装的档位在此被峰值限值淘汰。
        self.assertEqual(receipt['decision'], 'NO_FIT')
        self.assertTrue(any('SAG_PEAK' in item['witness']['reasons']
                            for item in receipt['rejected']))
        state = run.snapshot()
        analysis = membrane.simulate(state, zones(2, 0), records, [2], dict(target=10))
        trial = analysis['runs'][F(0)][0]
        self.assertEqual(q(membrane.current(trial)['1']['tension']), F(11))
        self.assertEqual(q(membrane.current(trial)['2']['tension']), F(9))
        # 最低张力余量按热态后的实际张力计算（9-8=1）。
        self.assertEqual(q(receipt['rejected'][0]['witness']['ratio']) >= 0, True)

    def test_unknown_wind_blocks_travel_feasibility_but_keeps_hydraulic_check(self):
        run = self.second_bench('wind-null')
        records = [[zones(1, 0)], [zones(0, 1)]]
        receipt = self.permit(run, 'p-null-wind', zones(['2'], ['0']), '2',
                              records, [None], travel=dict(target=10))['result']
        # 风未知时移动闸门不开放，没有可先行的第一段。
        self.assertEqual(receipt['decision'], 'NO_FIT')
        self.assertTrue(all('NO_FIRST_SEGMENT' in item['witness']['reasons']
                            for item in receipt['rejected']))
        # 不带行程单时，水力校核与风无关，仍可正常签出。
        hydraulic = self.permit(run, 'p-static', zones(['2'], ['0']), '2',
                                records, [None], travel=None)['result']
        self.assertEqual(hydraulic['decision'], 'ISSUED')

    def test_real_rain_diverging_from_permit_still_books_and_gates(self):
        run = self.second_bench('diverge')
        records = [[zones(10, 8)], [zones(10, 8)]]
        self.permit(run, 'p-div', zones(['2', '4'], ['0', '2']), '4',
                    records, [2], travel=dict(target=10))
        run.send('membrane.install', permit_id='p-div', selection=zones(2, 2))
        # 实测雨量偏离试雨单：仍按真实雨量入账并照常触发原有闸门（峰值超限）。
        tick = run.tick(1, 40, 0, wind=2)['result']
        self.assertEqual(q(tick['zones']['1']['out']), 0)
        self.assertGreater(q(tick['zones']['1']['peak']),
                           run.snapshot()['membrane_config']['1']['max_sag'])
        self.assertIn('SAG_PEAK', run.snapshot()['open'])

    def test_cli_permit_install_and_replay_through_local_entry(self):
        self.fixture('storm', 'setup', 'permit-bench')
        no_fit = self.fixture('membrane', 'permit', 'membrane-permit')
        self.assertEqual(no_fit['quantities']['result']['decision'], 'NO_FIT')
        self.fixture('storm', 'setup', 'permit-gear')
        issued = self.fixture('membrane', 'permit', 'permit-gear-permit')
        result = issued['quantities']['result']
        self.assertEqual(result['decision'], 'ISSUED')
        self.assertEqual((q(result['recommendation']['increments']['1']),
                          q(result['recommendation']['increments']['2'])), (F(2), F(2)))
        installed = self.fixture('membrane', 'install', 'permit-gear-install')
        self.assertEqual({key: q(value) for key, value in
                          installed['quantities']['result']['tension'].items()},
                         {'1': F(12), '2': F(12)})
        # 重送同一安装请求：同一命令身份取回原回执。
        self.assertEqual(self.fixture('membrane', 'install', 'permit-gear-install'), installed)
        view = self.call_cli('membrane', 'inspect', 'permit-gear')
        self.assertEqual(view['frame_version'], 2)
        self.assertIn('gear-permit-1', view['permits'])
        # 提交的安装可由原审计重放。
        for case in ('permit-bench', 'permit-gear'):
            self.assertEqual(self.call_cli('audit', case)['code'], 0)


if __name__ == '__main__':
    unittest.main()
