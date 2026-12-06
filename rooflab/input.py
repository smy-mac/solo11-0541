"""Wire schemas shared by command execution and replay."""
from functools import partial
from .model import Error, SIDES, ZONES, boolean, fields, ident, integer, mapping, number, require

CAUSES = ('SLACK', 'SAG_CURRENT', 'SAG_PEAK', 'OVERFLOW', 'WHEEL_LOAD', 'LOCK_LOAD', 'DRIVE')
EVIDENCE = dict(source_id=ident, evidence_id=ident)


def slot_specs(value, stored=False):
    """Normalize the receiving crew's consecutive one-second slot menu.

    Up to six slots; each lists at most eight non-negative displacement
    magnitudes (zero allowed).  An optional ``forecast`` beat attaches the
    zone rain (mm) and wind (m/s) arriving before that slot.
    """
    q = partial(number, stored=stored)
    require(type(value) is list and 1 <= len(value) <= 6, 'SLOT_COUNT', 2)
    result = []
    for slot in value:
        require(type(slot) is dict and 'amplitudes' in slot
                and set(slot) <= {'amplitudes', 'forecast'}, 'INVALID_SLOT', 2)
        amplitudes = slot['amplitudes']
        require(type(amplitudes) is list and 1 <= len(amplitudes) <= 8, 'AMPLITUDE_COUNT', 2)
        magnitudes, seen = [], set()
        for amplitude in amplitudes:
            magnitude = q(amplitude)
            require(magnitude >= 0, 'AMPLITUDE_NEGATIVE', 2)
            if magnitude not in seen:
                seen.add(magnitude)
                magnitudes.append(magnitude)
        forecast = None
        if slot.get('forecast') is not None:
            raw_forecast = slot['forecast']
            require(type(raw_forecast) is dict and set(raw_forecast) == {'rain', 'wind'},
                    'INVALID_FORECAST', 2)
            forecast = dict(rain=mapping(ZONES, q)(raw_forecast['rain']),
                            wind=q(raw_forecast['wind'], unknown=True))
        result.append(dict(amplitudes=magnitudes, forecast=forecast))
    return result


def known_causes(value, convert):
    require(type(value) is dict and set(value) <= set(CAUSES), 'INVALID_INCIDENTS', 2)
    return {key: convert(item) for key, item in value.items()}


def schema(action, mode, stored=False):
    q = partial(number, stored=stored)
    positive = partial(q, positive=True)
    ratio = partial(q, ratio=True)
    wind = partial(q, unknown=True)
    temp = partial(q, signed=True, unknown=True)
    sides = mapping(SIDES, q)
    zones = mapping(ZONES, q)
    delta = mapping(SIDES, partial(q, signed=True))
    slots = partial(slot_specs, stored=stored)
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
        'rail.reroute': dict(order_id=ident, target=q,
                             new_order_id=lambda value: None if value is None else ident(value),
                             slots=slots),
        'rail.plan': dict(case_id=ident, slots=slots),
        'membrane.temperature': dict(**observation, temperatures=mapping(ZONES, temp)),
        'membrane.observe-water': dict(**observation, water=zones),
        'storm.tick': dict(**EVIDENCE, beat=integer, wind=wind,
                           **({'rain': zones} if mode == 'joint' else {'inflow': q})),
        'storm.service': dict(**EVIDENCE, gutter=q, incidents=partial(known_causes, convert=integer),
                              **({'zones': zones} if mode == 'joint' else {})),
    }
    if action.endswith('.clear') and action.split('.')[0] in ('rail', 'membrane', 'storm'):
        return dict(**EVIDENCE, incidents=partial(known_causes, convert=reference))
    if action not in actions:
        raise Error(2, 'UNKNOWN_ACTION')
    return actions[action]
