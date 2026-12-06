"""在途改派（rail reroute / slot inquiry）的 SQLite + unittest 验收用例。

覆盖任务要求的四条主线：
  1. 两端查期：双侧 3 m 起步、首段左 1 右 0 到 (4,3)，五个时隙菜单下
     折返 0 m 最早第 4 秒、原向 10 m 最早第 5 秒，默认推荐稳定为最快交车；
  2. 折返接管：同一笔办理结束原单行走资格、新单号接管当前位置并保留交接；
  3. 雨后两种退段：双侧各退 1 触发右驱 12.5 > 11 的牵引拒绝，只退左 0.5
     单段合格但第 3 秒余量内无法双侧到端的时隙余量拒绝，两次拒绝不推进；
  4. 实走到端：左 1.75/右 1（右驱恰 11 kN）后接三段，第 4 秒双侧到 0，
     新单真实到端、原单在 (4,3) 交出且从未到达原目标，审计可重放。
另含原端继续（沿用原单段号）、受理前置条件/重算退回、菜单约束与 CLI 入口。
"""
import json
import shutil
import subprocess
import sys
import unittest
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from rooflab import audit, rail
from rooflab.demo import joint_setup
from rooflab.input import slot_specs
from rooflab.store import Store

ROOT = Path(__file__).resolve().parents[1]
AMP = ['0', '0.25', '0.5', '1', '1.75', '2']
SIDES = ('L', 'R')


def five_slots(with_first_forecast=True):
    first = ({'amplitudes': AMP,
              'forecast': {'rain': {'1': '0', '2': '0'}, 'wind': 2}}
             if with_first_forecast else {'amplitudes': AMP})
    return [first] + [{'amplitudes': AMP} for _ in range(4)]


def qtext(value):
    """Exact decimal wire text for a Fraction menu/plan value."""
    decimal = Decimal(value.numerator) / Decimal(value.denominator)
    return format(decimal.normalize(), 'f')


class Driver:
    """Minimal envelope driver mirroring rooflab.demo.Handover."""

    def __init__(self, store, name):
        self.store = store
        self.name = name
        self.version = 0
        self.seq = 0
        self.last_request = None

    def send(self, action, evidence=False, **data):
        self.seq += 1
        command_id = f'{self.name}:{self.seq}'
        if evidence:
            data = dict(data)
            data.update(source_id='exercise', evidence_id=command_id)
        request = dict(case_id=self.name, command_id=command_id,
                       expected_version=self.version, data=data)
        self.last_request = request
        receipt = self.store.command(action, request)
        if receipt['code'] == 0:
            self.version = receipt['version_after']
        return receipt

    def snapshot(self):
        return self.store.load(self.store.case(self.name))

    def inquire(self, slots=None):
        return rail.inquire(self.snapshot(), slot_specs(five_slots() if slots is None else slots))


class RerouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'roof.sqlite'
        self.store = Store(self.path)
        self.addCleanup(self.store.db.close)
        self.store.init()

    def setup_demo(self, name, *, start=3):
        """联合演示参数：双侧 start m，沟容量 10 L，右驱限值 11 kN。"""
        config = joint_setup(position=start)
        config['gutter_config']['capacity'] = 10
        config['rail_config']['drive_limit']['R'] = 11
        run = Driver(self.store, name)
        accepted = run.send('storm.setup', **config)
        self.assertEqual(accepted['code'], 0, accepted)
        started = run.send('rail.start', order_id='travel', target=10)
        self.assertEqual(started['code'], 0, started)
        first = run.send('rail.step', order_id='travel', segment=1,
                         delta={'L': 1, 'R': 0})
        self.assertEqual(first['code'], 0, first)
        self.assertEqual(run.snapshot()['position'], {'L': Fraction(4), 'R': Fraction(3)})
        return run

    def cli(self, *args, code=0):
        python = sys.executable or shutil.which('python3') or str(Path('/proc/self/exe').resolve())
        result = subprocess.run([python, '-B', '-m', 'rooflab', '--db', str(self.path), *args],
                                cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    # ------------------------------------------------------------------ #
    # 1. 两端查期：最早秒数、逐秒安排、稳定默认、查期不移动
    # ------------------------------------------------------------------ #
    def test_inquiry_both_ends_timings_arrangement_and_default(self):
        run = self.setup_demo('inquiry')
        inquiry = run.inquire()
        # 稳定的默认推荐：最快交车（折返 4s 优于原向 5s）。
        self.assertEqual(inquiry['default_target'], 0)
        self.assertEqual(inquiry['default_rule'], 'EARLIEST_HANDOVER_TIE_KEEP_ORIGINAL')
        turn = inquiry['endpoints']['0']
        forward = inquiry['endpoints']['10']
        self.assertTrue(turn['reachable'])
        self.assertTrue(forward['reachable'])
        self.assertEqual(turn['earliest_second'], 4)
        self.assertEqual(len(turn['arrangement']), 4)
        self.assertEqual(forward['earliest_second'], 5)
        self.assertEqual(len(forward['arrangement']), 5)
        # 锁定与原型一致的首秒选择与量级（符号随折返端位为负）。
        first_turn = turn['arrangement'][0]
        self.assertFalse(first_turn['wait'])
        self.assertEqual(first_turn['magnitudes'], {'L': Fraction(7, 4), 'R': Fraction(1, 2)})
        self.assertEqual(first_turn['delta'], {'L': Fraction(-7, 4), 'R': Fraction(-1, 2)})
        # 安排的每一步都必须是双侧共同核算；只有最后一步双侧同时到端。
        for report, target in ((turn, 0), (forward, 10)):
            for index, step in enumerate(report['arrangement'], start=1):
                self.assertEqual(step['second'], index)
                if index < report['earliest_second']:
                    self.assertFalse(all(p == target for p in step['position'].values()))
            self.assertEqual(report['arrangement'][-1]['position'],
                             {'L': Fraction(target), 'R': Fraction(target)})
        # 重复查期结果稳定；查期本身不落事实、不移动。
        again = run.inquire()
        self.assertEqual(again['endpoints'], inquiry['endpoints'])
        self.assertEqual(run.version, 3)
        self.assertEqual(run.snapshot()['position'], {'L': Fraction(4), 'R': Fraction(3)})
        self.assertEqual(self.store.db.execute(
            'SELECT COUNT(*) FROM facts WHERE case_id=?', ('inquiry',)).fetchone()[0], 3)

    def test_inquiry_unreachable_when_horizon_or_menus_cannot_jointly_arrive(self):
        run = self.setup_demo('inquiry-nosolve')
        # 菜单只有 0：任何一秒都只能双侧等待，(4,3) 永远到不了任一端。
        wait_slots = [{'amplitudes': ['0']} for _ in range(5)]
        inquiry = run.inquire(wait_slots)
        self.assertFalse(inquiry['endpoints']['0']['reachable'])
        self.assertFalse(inquiry['endpoints']['10']['reachable'])
        self.assertIsNone(inquiry['default_target'])
        # 只有三个时隙时，折返最快也要 4 秒、原向 5 秒，两端都无解；
        # 无解端位不得靠单侧到达算成有解（BFS 要求双侧同时到端）。
        short_slots = five_slots()[:3]
        short = run.inquire(short_slots)
        self.assertFalse(short['endpoints']['0']['reachable'])
        self.assertFalse(short['endpoints']['10']['reachable'])

    # ------------------------------------------------------------------ #
    # 2. 显式选择另一条路线：继续原端，沿用原单与段号并真实到 10 m
    # ------------------------------------------------------------------ #
    def test_explicit_continue_keeps_original_order_and_segment_numbers(self):
        run = self.setup_demo('continue')
        inquiry = run.inquire()
        # 默认推荐是折返 0；值班员仍可对原端 10 下达明确指令。
        receipt = run.send('rail.reroute', order_id='travel', target=10,
                           new_order_id=None, slots=five_slots())
        self.assertEqual(receipt['code'], 0, receipt)
        result = receipt['quantities']['result']
        self.assertEqual(result['mode'], 'CONTINUE')
        self.assertEqual(result['order_id'], 'travel')
        self.assertEqual(result['deadline'], 5)
        snapshot = run.snapshot()
        self.assertEqual(snapshot['active'], 'travel')
        self.assertEqual(snapshot['orders']['travel']['status'], 'ACTIVE')
        self.assertEqual(snapshot['orders']['travel']['last_segment'], 1)
        self.assertEqual(snapshot['orders']['travel']['slot_used'], 0)
        self.assertEqual(set(snapshot['orders']), {'travel'})
        # 按查期给出的原向逐秒安排，从原单第 2 段继续报段。
        plan = inquiry['endpoints']['10']['arrangement']
        for segment, step in enumerate(plan, start=2):
            delta = {side: qtext(step['delta'][side]) for side in SIDES}
            accepted = run.send('rail.step', order_id='travel', segment=segment, delta=delta)
            self.assertEqual(accepted['code'], 0, accepted)
        snapshot = run.snapshot()
        self.assertEqual(snapshot['position'], {'L': Fraction(10), 'R': Fraction(10)})
        self.assertEqual(snapshot['orders']['travel']['status'], 'ARRIVED')
        self.assertIsNone(snapshot['active'])
        self.assertEqual(audit.audit(self.store, 'continue')['differences'], [])

    def test_plain_order_without_reroute_still_reports_segments(self):
        run = self.setup_demo('plain')
        accepted = run.send('rail.step', order_id='travel', segment=2,
                            delta={'L': 1, 'R': 1})
        self.assertEqual(accepted['code'], 0, accepted)
        snapshot = run.snapshot()
        self.assertEqual(snapshot['position'], {'L': Fraction(5), 'R': Fraction(4)})
        self.assertNotIn('arrangement', snapshot['orders']['travel'])

    # ------------------------------------------------------------------ #
    # 3. 折返接管 + 雨后两种退段不受理 + 实走到端 + 审计重放
    # ------------------------------------------------------------------ #
    def test_turnback_takeover_rain_two_retreat_rejections_and_arrival(self):
        run = self.setup_demo('wet-turn')
        self.assertEqual(run.inquire()['endpoints']['0']['earliest_second'], 4)

        # 确认折返：同一笔办理结束原单行走资格，新单号接管 (4,3)。
        reroute = run.send('rail.reroute', order_id='travel', target=0,
                           new_order_id='turn-1', slots=five_slots())
        self.assertEqual(reroute['code'], 0, reroute)
        turned = reroute['quantities']['result']
        self.assertEqual(turned['mode'], 'TURNBACK')
        self.assertEqual(turned['old_order'], 'travel')
        self.assertEqual(turned['new_order'], 'turn-1')
        self.assertEqual(turned['deadline'], 4)
        snapshot = run.snapshot()
        old = snapshot['orders']['travel']
        new = snapshot['orders']['turn-1']
        self.assertEqual(old['status'], 'HANDED_OVER')
        self.assertEqual(old['target'], Fraction(10))
        self.assertEqual(old['last_segment'], 1)
        self.assertEqual(old['handover'],
                         {'to_order': 'turn-1', 'at': {'L': Fraction(4), 'R': Fraction(3)}})
        self.assertEqual(new['status'], 'ACTIVE')
        self.assertEqual(new['target'], Fraction(0))
        self.assertEqual(new['direction'], -1)
        self.assertEqual(new['last_segment'], 0)
        self.assertEqual(new['slot_used'], 0)
        self.assertEqual(new['handover'],
                         {'from_order': 'travel', 'at': {'L': Fraction(4), 'R': Fraction(3)}})
        self.assertEqual(snapshot['active'], 'turn-1')
        self.assertEqual(snapshot['rail_state'], 'TRAVELLING')
        # 改派受理不是到站、也没有添位移：段实绩仍只有原单第 1 段。
        self.assertEqual(set(snapshot['segments']), {'3'})
        self.assertEqual(snapshot['segments']['3']['order_id'], 'travel')

        # 第一秒前按正常入口报实测雨拍：风 2，一区无雨，二区 8 mm。
        rain = run.send('storm.tick', evidence=True, beat=1, wind=2,
                        rain={'1': '0', '2': '8'})
        self.assertEqual(rain['code'], 0, rain)
        self.assertEqual(rain['quantities']['result']['zones']['2']['after'], '6/1')
        snapshot = run.snapshot()
        self.assertEqual(snapshot['water'], {'1': Fraction(0), '2': Fraction(6)})
        reactions = rail.loads(snapshot)['reactions']
        self.assertEqual(reactions, {'L': Fraction(15, 2), 'R': Fraction(21, 2)})
        self.assertEqual(rail.loads(snapshot)['overloaded'], [])
        self.assertEqual(snapshot['orders']['turn-1']['status'], 'ACTIVE')

        # 不受理一：双侧各退 1 m，右驱需求 10.5 + 2*0.5 + ... = 12.5 > 11。
        both = run.send('rail.step', order_id='turn-1', segment=1,
                        delta={'L': -1, 'R': -1})
        self.assertEqual(both['code'], 3)
        self.assertEqual(both['reasons'], ['TRACTION_R'])
        self.assertEqual(both['quantities']['traction']['R'], '25/2')

        # 不受理二：只退左 0.5 m 单段合格（试算端点 (3.5,3)），但按新水账
        # 在已确认的第 4 秒交车余量下只剩 3 秒，找不到双侧共同到端的走法。
        left_only = run.send('rail.step', order_id='turn-1', segment=1,
                             delta={'L': '-0.5', 'R': '0'})
        self.assertEqual(left_only['code'], 3)
        self.assertIn('SLOT_MARGIN', left_only['reasons'])
        self.assertIn('NO_COMPLETION_IN_SLOTS', left_only['reasons'])
        self.assertEqual(left_only['quantities']['slot'], 1)
        self.assertEqual(left_only['quantities']['remaining_seconds'], 3)
        self.assertEqual(left_only['quantities']['candidate'],
                         {'L': '7/2', 'R': '3/1'})

        # 两次不受理都保留雨拍、折返单和未使用的第一秒：位置/段号/时隙不动。
        snapshot = run.snapshot()
        self.assertEqual(snapshot['position'], {'L': Fraction(4), 'R': Fraction(3)})
        self.assertEqual(snapshot['beat'], 1)
        self.assertEqual(snapshot['water']['2'], Fraction(6))
        self.assertEqual(snapshot['orders']['turn-1']['last_segment'], 0)
        self.assertEqual(snapshot['orders']['turn-1']['slot_used'], 0)
        self.assertEqual(snapshot['active'], 'turn-1')
        self.assertEqual(len(snapshot['ledger']), 1)

        # 受理三（实际首段）：左退 1.75、右退 1；右驱恰好 11 kN（等值可过）。
        accepted = run.send('rail.step', order_id='turn-1', segment=1,
                             delta={'L': '-1.75', 'R': -1})
        self.assertEqual(accepted['code'], 0, accepted)
        self.assertEqual(accepted['quantities']['result']['traction'],
                         {'L': '15/2', 'R': '11/1'})
        self.assertEqual(accepted['quantities']['result']['position'],
                         {'L': '9/4', 'R': '2/1'})
        c_request = dict(run.last_request)
        snapshot = run.snapshot()
        self.assertEqual(snapshot['position'], {'L': Fraction(9, 4), 'R': Fraction(2)})
        self.assertEqual(snapshot['orders']['turn-1']['slot_used'], 1)

        # 随后双侧各退 1 m 两次。
        second = run.send('rail.step', order_id='turn-1', segment=2,
                          delta={'L': -1, 'R': -1})
        self.assertEqual(second['code'], 0, second)
        self.assertEqual(second['quantities']['result']['position'],
                         {'L': '5/4', 'R': '1/1'})
        self.assertEqual(second['quantities']['result']['traction']['R'], '11/1')
        third = run.send('rail.step', order_id='turn-1', segment=3,
                         delta={'L': -1, 'R': -1})
        self.assertEqual(third['code'], 0, third)
        self.assertEqual(third['quantities']['result']['position'],
                         {'L': '1/4', 'R': '0/1'})

        # 最后仅左侧再退 0.25 m，第 4 秒双侧到 0 m。
        fourth = run.send('rail.step', order_id='turn-1', segment=4,
                          delta={'L': '-0.25', 'R': 0})
        self.assertEqual(fourth['code'], 0, fourth)
        self.assertEqual(fourth['quantities']['result']['position'],
                         {'L': '0/1', 'R': '0/1'})

        snapshot = run.snapshot()
        self.assertEqual(snapshot['position'], {'L': Fraction(0), 'R': Fraction(0)})
        self.assertEqual(snapshot['orders']['turn-1']['status'], 'ARRIVED')
        self.assertIsNone(snapshot['active'])
        self.assertEqual(snapshot['rail_state'], 'AT_END')
        # 原单在 (4,3) 交出，目标 10 始终保留且从未到达。
        old = snapshot['orders']['travel']
        self.assertEqual(old['status'], 'HANDED_OVER')
        self.assertEqual(old['target'], Fraction(10))
        self.assertEqual(old['handover']['at'], {'L': Fraction(4), 'R': Fraction(3)})
        self.assertNotEqual(old['status'], 'ARRIVED')
        # 新单四段实绩齐全，段号在新单内从 1 连续。
        for version, segment in (('6', 1), ('7', 2), ('8', 3), ('9', 4)):
            row = snapshot['segments'][version]
            self.assertEqual((row['order_id'], row['segment']), ('turn-1', segment))
        self.assertEqual(run.version, 9)
        self.assertEqual(self.store.db.execute(
            'SELECT COUNT(*) FROM facts WHERE case_id=?', ('wet-turn',)).fetchone()[0], 9)

        # 重送成功的实走段只取回原回执（命令身份幂等）。
        replay = self.store.command('rail.step', c_request)
        self.assertEqual(replay, accepted)

        # 现有审计按事实重放这次交接与雨后行走，投影/回执/身份全无差异。
        report = audit.audit(self.store, 'wet-turn')
        self.assertEqual(report['code'], 0, report['differences'])
        self.assertEqual(report['differences'], [])

    # ------------------------------------------------------------------ #
    # 4. 受理前置条件与确认时按当下实账重算
    # ------------------------------------------------------------------ #
    def test_reroute_requires_active_order_and_gates(self):
        run = self.setup_demo('gate-wind')
        # 超风限雨拍入账后，联动闸门把原单挂起。
        windy = run.send('storm.tick', evidence=True, beat=1, wind=3,
                         rain={'1': '0', '2': '0'})
        self.assertEqual(windy['code'], 0, windy)
        self.assertEqual(run.snapshot()['orders']['travel']['status'], 'SUSPENDED')
        rejected = run.send('rail.reroute', order_id='travel', target=0,
                            new_order_id='x', slots=five_slots())
        self.assertEqual(rejected['code'], 3)
        self.assertTrue({'ORDER_STATUS', 'REROUTE_GATE'} & set(rejected['reasons']))
        self.assertEqual(run.snapshot()['active'], 'travel')
        self.assertNotIn('x', run.snapshot()['orders'])

        # 没有活动单（只初始化、未开单）。
        bare = Driver(self.store, 'no-order')
        config = joint_setup(position=3)
        config['gutter_config']['capacity'] = 10
        config['rail_config']['drive_limit']['R'] = 11
        self.assertEqual(bare.send('storm.setup', **config)['code'], 0)
        missing = bare.send('rail.reroute', order_id='travel', target=0,
                            new_order_id='x', slots=five_slots())
        self.assertEqual(missing['code'], 3)
        self.assertIn('NO_MATCHING_ORDER', missing['reasons'])

    def test_confirmation_recomputes_and_rejects_stale_route(self):
        run = self.setup_demo('stale')
        wait_only = [{'amplitudes': ['0']} for _ in range(5)]
        rejected = run.send('rail.reroute', order_id='travel', target=0,
                            new_order_id='z', slots=wait_only)
        self.assertEqual(rejected['code'], 3)
        self.assertIn('REROUTE_TARGET_UNREACHABLE', rejected['reasons'])
        snapshot = run.snapshot()
        self.assertEqual(snapshot['active'], 'travel')
        self.assertNotIn('z', snapshot['orders'])
        self.assertNotIn('arrangement', snapshot['orders']['travel'])
        self.assertEqual(run.version, 3)

    def test_step_outside_slot_menu_rejected_without_advancing(self):
        run = self.setup_demo('menu')
        confirmed = run.send('rail.reroute', order_id='travel', target=0,
                             new_order_id='menu-turn', slots=five_slots())
        self.assertEqual(confirmed['code'], 0, confirmed)
        # 0.75 满足原移动规则（速度/慢区/牵引均合法），但不在第一秒名单内。
        bad = run.send('rail.step', order_id='menu-turn', segment=1,
                       delta={'L': '-0.75', 'R': '0'})
        self.assertEqual(bad['code'], 3)
        self.assertIn('SLOT_AMPLITUDE', bad['reasons'])
        snapshot = run.snapshot()
        self.assertEqual(snapshot['position'], {'L': Fraction(4), 'R': Fraction(3)})
        self.assertEqual(snapshot['orders']['menu-turn']['last_segment'], 0)
        self.assertEqual(snapshot['orders']['menu-turn']['slot_used'], 0)

    # ------------------------------------------------------------------ #
    # 5. CLI 提交与查询入口（rail reroute 提交、rail plan 查期、rail query、audit）
    # ------------------------------------------------------------------ #
    def test_cli_plan_reroute_query_and_audit_entries(self):
        config = joint_setup(position=3)
        config['gutter_config']['capacity'] = 10
        config['rail_config']['drive_limit']['R'] = 11
        work = Path(self.temp.name)

        def envelope(command_id, version, data):
            return dict(case_id='cli-case', command_id=command_id,
                        expected_version=version, data=data)

        (work / 'setup.json').write_text(json.dumps(envelope('cli-setup', 0, config)),
                                          encoding='utf-8')
        (work / 'start.json').write_text(json.dumps(envelope(
            'cli-start', 1, dict(order_id='travel', target=10))), encoding='utf-8')
        (work / 'step.json').write_text(json.dumps(envelope(
            'cli-step', 2, dict(order_id='travel', segment=1, delta={'L': 1, 'R': 0}))),
            encoding='utf-8')
        plan_doc = dict(case_id='cli-case', slots=five_slots())
        (work / 'plan.json').write_text(json.dumps(plan_doc), encoding='utf-8')
        reroute_doc = envelope('cli-reroute', 3, dict(order_id='travel', target=0,
                                                      new_order_id='cli-turn',
                                                      slots=five_slots()))
        (work / 'reroute.json').write_text(json.dumps(reroute_doc), encoding='utf-8')

        self.assertEqual(self.cli('storm', 'setup', str(work / 'setup.json'))['decision'],
                         'ACCEPTED')
        self.assertEqual(self.cli('rail', 'start', str(work / 'start.json'))['decision'],
                         'ACCEPTED')
        self.assertEqual(self.cli('rail', 'step', str(work / 'step.json'))['decision'],
                         'ACCEPTED')
        plan = self.cli('rail', 'plan', str(work / 'plan.json'))
        self.assertEqual(plan['code'], 0)
        self.assertEqual(plan['default_target'], 0)
        self.assertEqual(plan['endpoints']['0']['earliest_second'], 4)
        self.assertEqual(plan['endpoints']['10']['earliest_second'], 5)
        # schedule 别名 + 信封形查期文档同样可用（查期不校验/推进版本）。
        envelope_plan = dict(case_id='cli-case', command_id='plan-envelope',
                             expected_version=3, data=dict(slots=five_slots()))
        (work / 'plan-envelope.json').write_text(json.dumps(envelope_plan), encoding='utf-8')
        scheduled = self.cli('rail', 'schedule', str(work / 'plan-envelope.json'))
        self.assertEqual(scheduled['code'], 0)
        self.assertEqual(scheduled['endpoints']['0']['earliest_second'], 4)
        reroute = self.cli('rail', 'reroute', str(work / 'reroute.json'))
        self.assertEqual(reroute['code'], 0, reroute)
        self.assertEqual(reroute['quantities']['result']['mode'], 'TURNBACK')
        view = self.cli('rail', 'query', 'cli-case')
        self.assertEqual(view['active'], 'cli-turn')
        self.assertEqual(view['slot_budgets']['cli-turn']['deadline'], 4)
        self.assertTrue(view['slot_margin']['completion_available'])
        self.assertEqual(view['slot_margin']['remaining_seconds'], 4)
        report = self.cli('audit', 'cli-case')
        self.assertEqual(report['code'], 0)
        self.assertEqual(report['differences'], [])


if __name__ == '__main__':
    unittest.main()
