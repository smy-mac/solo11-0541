"""Deterministic offline handovers through the same service as the CLI."""
from .model import Error


def joint_setup(position=6, engaged=False, shared_power=None, gutter_capacity=1):
    zone = dict(length=10, alpha='0.001', reference=20, tension=10, minimum=8,
                stiffness=10, dry=6, base=2, q=1, max_sag=1, area=1, drain=4, beta=2)
    config = dict(length=10, slow_zone=2, fast_speed=2, slow_speed=1, skew_limit=1, mu=1,
                  skew_force=2, left_share={'1': '0.75', '2': '0.25'},
                  front_share={'L': '0.5', 'R': '0.5'},
                  wheel_limit={side: dict(front=8, rear=8) for side in 'LR'},
                  drive_limit=pair(12, 12), wind_limit=2, lock_coefficient=pair(1, 1),
                  lock_limit=pair(15, 15))
    if shared_power is not None:
        config['shared_power'] = shared_power
    return dict(mode='joint', rail_config=config, position=pair(position, position), engaged=engaged,
                membrane_config={'1': zone.copy(), '2': zone.copy()}, temperatures=zones(20, 20),
                water=zones(0, 0), gutter_config=dict(capacity=gutter_capacity, outflow=1),
                gutter=0, wind=2)


def pair(left, right):
    return dict(L=left, R=right)


def zones(first, second):
    return {'1': first, '2': second}


class Handover:
    def __init__(self, store, name):
        self.store, self.name, self.version, self.index = store, name, 0, 0
        self.receipts = []
        self.requests = []

    def send(self, action, code=0, evidence=False, **data):
        self.index += 1
        identity = f'{self.name}:{self.index}'
        if evidence:
            data.update(source_id='exercise', evidence_id=identity)
        request = dict(case_id=self.name, command_id=identity, expected_version=self.version, data=data)
        try:
            receipt = self.store.command(action, request)
        except Error as error:
            if error.code == code:
                return dict(reasons=list(error.reasons))
            raise
        if receipt['code'] != code:
            raise RuntimeError(f'{identity} {action}: {receipt}')
        self.version = receipt['version_after']
        self.receipts.append(receipt)
        self.requests.append((action, request))
        return receipt['quantities']

    def start(self, target=10):
        return self.send('rail.start', order_id='travel', target=target)

    def move(self, segment, left=1, right=1, action='step', **kwargs):
        code = kwargs.pop('code', 0)
        return self.send('rail.'+action, code=code, order_id='travel', segment=segment,
                         delta=pair(left, right), **kwargs)

    def schedules(self, left=1, right=1):
        """Read-only schedule feasibility query; the case version is unchanged."""
        before = self.version
        result = self.store.command('rail.schedule', dict(
            case_id=self.name, command_id=f'{self.name}:query:{self.index+1}',
            expected_version=self.version,
            data=dict(order_id='travel', delta=pair(left, right))))
        assert self.version == before
        return result

    def shared_move(self, segment, schedule, left=1, right=1, action='step', **kwargs):
        code = kwargs.pop('code', 0)
        return self.send('rail.'+action, code=code, order_id='travel', segment=segment,
                         delta=pair(left, right), schedule=schedule, **kwargs)

    def tick(self, beat, first=0, second=0, wind=2):
        return self.send('storm.tick', evidence=True, beat=beat, rain=zones(first, second), wind=wind)

    def clear(self, refs, *causes, action='storm.clear'):
        return self.send(action, evidence=True, incidents={cause: dict(generation=1, reference=refs[cause])
                                                          for cause in causes})

    def resume(self, code=0):
        return self.send('rail.resume', code=code, order_id='travel')

    def snapshot(self):
        return self.store.load(self.store.case(self.name))


def drive_path(run, unknown=False):
    run.send('storm.setup', **joint_setup())
    run.start()
    run.move(1, 2, 2, code=3)
    run.move(1)
    run.move(2, action='interrupt', actual=None if unknown else pair(1, 0), evidence=True)
    interruption = run.requests[-1], run.receipts[-1]
    run.store.reopen()
    run.send('rail.locate', code=4, evidence=True, generation=0, position=pair(8, 7), repaired=True)
    run.send('rail.locate', evidence=True, generation=1, position=pair(8, 7), repaired=True)
    fixed = run.move(3, 0, 1, action='align', generation=1)
    correction = run.requests[-1], run.receipts[-1]
    for request, receipt in (interruption, correction):
        if run.store.command(*request) != receipt:
            raise RuntimeError('Drive fact replay did not return its original receipt')
    run.clear(fixed['references'], 'DRIVE')
    run.resume()
    run.move(4)
    arrived = run.move(5)
    locks = run.send('rail.lock')['result']
    return dict(locks=locks, correction=fixed['result']['traction'], position=arrived['position'])


def rain_path(run):
    run.send('storm.setup', **joint_setup())
    run.start()
    first = run.tick(1, 8)
    run.move(1)
    second = run.tick(2, 8, 8)
    run.store.reopen()
    pumped = run.send('storm.service', evidence=True, gutter=1, zones=zones('13.2', 6),
                      incidents={reason: 1 for reason in second['incident_reasons']})
    run.resume(code=3)
    dry = run.tick(3)
    run.clear(dry['references'], *second['incident_reasons'])
    run.resume()
    resumed = run.move(2)
    return dict(first=first['result'], second=second['result'], extracted=pumped['result']['removed'],
                position=resumed['position'])


def heat_path(run):
    run.send('storm.setup', **joint_setup(10, True))
    run.tick(1, wind=3)
    wind_denial = run.send('rail.unlock', code=3)
    overload = run.tick(2, wind=4)
    calm = run.tick(3)
    run.send('storm.clear', code=4, evidence=True, incidents={
        'LOCK_LOAD': dict(generation=0, reference=calm['references']['LOCK_LOAD'])})
    run.clear(calm['references'], 'LOCK_LOAD')
    hot = run.send('membrane.temperature', evidence=True, observation=1, temperatures=zones(45, 45))
    run.send('rail.unlock', code=3)
    warm = run.send('membrane.temperature', evidence=True, observation=2, temperatures=zones(40, 40))
    run.clear(warm['references'], 'SLACK')
    run.send('rail.unlock')
    run.start(0)
    departed = run.move(1, -1, -1)
    run.store.reopen()
    return dict(wind_denial=wind_denial, overload=overload['incident_reasons'],
                hot=hot['result'], warm=warm['result'], position=departed['position'])


PATHS = {'demo-drive': drive_path, 'demo-rain': rain_path, 'demo-heat': heat_path}


def demo(store):
    return {name: path(Handover(store, name)) for name, path in PATHS.items()}
