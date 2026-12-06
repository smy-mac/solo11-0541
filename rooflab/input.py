"""Wire schemas shared by command execution and replay."""
from functools import partial
from .model import Error, SIDES, ZONES, boolean, fields, ident, integer, mapping, number, require

CAUSES = ('SLACK', 'SAG_CURRENT', 'SAG_PEAK', 'OVERFLOW', 'WHEEL_LOAD', 'LOCK_LOAD', 'DRIVE')
EVIDENCE = dict(source_id=ident, evidence_id=ident)


def known_causes(value, convert):
    require(type(value) is dict and set(value) <= set(CAUSES), 'INVALID_INCIDENTS', 2)
    return {key: convert(item) for key, item in value.items()}


def quantity_list(convert):
    def check(value):
        require(type(value) is list and value, 'INVALID_LIST', 2)
        return [convert(item) for item in value]
    return check


def rainfall_records(convert):
    def check(value):
        require(type(value) is list and len(value) == 2, 'INVALID_RECORDS', 2)
        records = [quantity_list(mapping(ZONES, convert))(record) for record in value]
        require(len(records[0]) == len(records[1]) and len(records[0]) >= 1, 'INVALID_RECORDS', 2)
        return records
    return check


def permit_input(q, wind):
    def check(value):
        require(type(value) is dict, 'INVALID_FIELDS', 2)
        require(set(value) == {'permit_id', 'options', 'total', 'records', 'winds', 'travel'},
                'INVALID_FIELDS', 2)
        data = dict(permit_id=ident(value['permit_id']),
                    options=mapping(ZONES, quantity_list(q))(value['options']),
                    total=q(value['total']),
                    records=rainfall_records(q)(value['records']),
                    winds=quantity_list(wind)(value['winds']),
                    travel=None if value['travel'] is None
                    else fields(value['travel'], dict(target=q)))
        require(len(data['winds']) == len(data['records'][0]), 'WIND_BEAT_MISMATCH', 2)
        return data
    return check


def schema(action, mode, stored=False):
    q = partial(number, stored=stored)
    positive = partial(q, positive=True)
    ratio = partial(q, ratio=True)
    wind = partial(q, unknown=True)
    temp = partial(q, signed=True, unknown=True)
    sides = mapping(SIDES, q)
    zones = mapping(ZONES, q)
    delta = mapping(SIDES, partial(q, signed=True))
    rail = dict(length=positive, slow_zone=positive, fast_speed=positive, slow_speed=positive,
                skew_limit=positive, mu=q, skew_force=q, left_share=mapping(ZONES, ratio),
                front_share=mapping(SIDES, ratio), wheel_limit=mapping(SIDES, mapping(('front','rear'), positive)),
                drive_limit=mapping(SIDES, positive), wind_limit=positive,
                lock_coefficient=sides, lock_limit=mapping(SIDES, positive))
    zone = dict(length=positive, alpha=q, reference=partial(q, signed=True), tension=q,
                minimum=positive, stiffness=q, dry=q, base=q, q=positive, max_sag=positive,
                area=positive, drain=q, beta=q)
    rail_setup = dict(rail_config=partial(fields, schema=rail), position=sides, engaged=boolean)
    membrane_setup = dict(membrane_config=mapping(ZONES, partial(fields, schema=zone)),
                          temperatures=mapping(ZONES, temp), water=zones)
    gutter_setup = dict(gutter_config=partial(fields, schema=dict(capacity=positive, outflow=q)),
                        gutter=q, wind=wind)
    order = dict(order_id=ident)
    step = dict(**order, segment=integer, delta=delta)
    observation = dict(**EVIDENCE, observation=integer)
    reference = partial(fields, schema=dict(generation=integer, reference=integer))
    actions = {
        'rail.setup': dict(**rail_setup, fixed_loads=zones, wind=q),
        'membrane.setup': membrane_setup,
        'storm.setup': dict(**gutter_setup, **(dict(**rail_setup, **membrane_setup) if mode == 'joint' else {})),
        'rail.start': dict(**order, target=q), 'rail.step': step,
        'rail.interrupt': dict(**step, **EVIDENCE, actual=lambda v: None if v is None else delta(v)),
        'rail.align': dict(**step, generation=integer),
        'rail.locate': dict(**EVIDENCE, generation=integer, position=sides, repaired=boolean),
        'rail.resume': order, 'rail.lock': {}, 'rail.unlock': {},
        'membrane.temperature': dict(**observation, temperatures=mapping(ZONES, temp)),
        'membrane.observe-water': dict(**observation, water=zones),
        'membrane.permit': ('permit',),
        'membrane.install': dict(permit_id=ident, selection=zones),
        'storm.tick': dict(**EVIDENCE, beat=integer, wind=wind,
                           **({'rain': zones} if mode == 'joint' else {'inflow': q})),
        'storm.service': dict(**EVIDENCE, gutter=q, incidents=partial(known_causes, convert=integer),
                              **({'zones': zones} if mode == 'joint' else {})),
    }
    if action.endswith('.clear') and action.split('.')[0] in ('rail', 'membrane', 'storm'):
        return dict(**EVIDENCE, incidents=partial(known_causes, convert=reference))
    if action not in actions:
        raise Error(2, 'UNKNOWN_ACTION')
    selected = actions[action]
    return permit_input(q, wind) if selected == ('permit',) else selected
