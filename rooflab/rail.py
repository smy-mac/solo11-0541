"""Rail travel, axle reactions and paired end locks."""
from fractions import Fraction
from . import membrane
from .model import Error, SIDES, require


def loads(state):
    config = state['rail_config']
    if state['mode'] == 'rail':
        weights = state['fixed_loads']
    else:
        weights = {key: zone['dry'] + zone['q'] * state['water'][key]
                   for key, zone in state['membrane_config'].items()}
    left = sum(weight * config['left_share'][key] for key, weight in weights.items())
    reactions = {'L': left, 'R': sum(weights.values()) - left}
    wheels = {}
    overloaded = []
    for side, reaction in reactions.items():
        front = reaction * config['front_share'][side]
        wheels[side] = {'front': front, 'rear': reaction-front}
        overloaded.extend(f'{side}.{wheel}' for wheel, demand in wheels[side].items()
                          if demand > config['wheel_limit'][side][wheel])
    return dict(weights=weights, reactions=reactions, wheels=wheels, overloaded=overloaded)


def wind(state):
    return state['weather'][str(state['beat'])]['wind'] if 'weather' in state else state['fixed_wind']


def lock_loads(state):
    speed = wind(state)
    config = state['rail_config']
    return {side: dict(demand=None, excess=None) if speed is None else
            dict(demand=demand, excess=max(Fraction(0), demand-config['lock_limit'][side]))
            for side, reaction in loads(state)['reactions'].items()
            for demand in [None if speed is None else reaction + config['lock_coefficient'][side]*speed**2]}


def gates(state, *, moving=True, ignore_drive=False):
    reasons = []
    if moving:
        if state['position'] is None:
            reasons.append('POSITION_UNKNOWN')
        if state['lock'] != 'RELEASED':
            reasons.append('LOCK_ENGAGED')
        speed = wind(state)
        if speed is None or speed > state['rail_config']['wind_limit']:
            reasons.append('WIND_UNKNOWN' if speed is None else 'WIND_LIMIT')
    if set(state['open']) - ({'DRIVE'} if ignore_drive else set()):
        reasons.append('OPEN_INCIDENT')
    if 'frames' in state and any(frame['state'] != 'OK' for frame in membrane.current(state).values()):
        reasons.append('MEMBRANE_GATE')
    if loads(state)['overloaded']:
        reasons.append('WHEEL_LOAD')
    return reasons


def first_segment(state, side, direction, step=None):
    """Trial a single-side first segment without mutating the parked state."""
    config = state['rail_config']
    pos = state['position']
    reasons = gates(state)
    if step is None:
        # 第一段按慢速度档试算，与班组单走一侧 1 m 的办理一致。
        step = config['slow_speed']
    delta = {other: 0 for other in SIDES}
    delta[side] = direction*step
    end = {name: pos[name]+delta[name] for name in SIDES}
    after = direction*(end['L']-end['R'])
    move = delta[side]
    if move*direction < 0 or abs(move) > config['fast_speed']:
        reasons.append(f'DIRECTION_OR_SPEED_{side}')
    if not 0 <= end[side] <= config['length']:
        reasons.append(f'RAIL_BOUNDS_{side}')
    if (min(pos[side], end[side]) <= config['slow_zone']
            or max(pos[side], end[side]) >= config['length']-config['slow_zone']):
        if abs(move) > config['slow_speed']:
            reasons.append(f'SLOW_ZONE_{side}')
    if abs(after) > config['skew_limit']:
        reasons.append('SKEW_LIMIT')
    result = loads(state)
    # 与 rail.move 同一公式：L 侧领先量为 after，R 侧为 -after。
    lead = after if side == 'L' else -after
    traction = config['mu']*result['reactions'][side] + config['skew_force']*max(Fraction(0), lead)
    if traction > config['drive_limit'][side]:
        reasons.append(f'TRACTION_{side}')
    return dict(side=side, step=step, delta=delta, candidate=end, skew=abs(after),
                traction=traction, headroom=config['drive_limit'][side]-traction,
                loads=result, feasible=not reasons, reasons=reasons)


def at_end(state):
    pos = state['position']
    return pos is not None and pos['L'] == pos['R'] and pos['L'] in (0, state['rail_config']['length'])


def parked(state):
    return 'AT_END' if at_end(state) else 'PARKED'


def setup(state, data):
    state.update(rail_config=data['rail_config'], position=data['position'],
                 lock='ENGAGED' if data['engaged'] else 'RELEASED', orders={}, segments={}, active=None,
                 wheel_frames={}, lock_frames={})
    c = state['rail_config']
    require(2*c['slow_zone'] < c['length'] and c['slow_speed'] <= c['fast_speed'], 'RAIL_CONFIG', 2)
    require(state['position']['L'] == state['position']['R'] <= c['length'], 'INITIAL_POSITION')
    require(not data['engaged'] or at_end(state), 'INITIAL_LOCK')
    if state['mode'] == 'rail':
        state.update(fixed_loads=data['fixed_loads'], fixed_wind=data['wind'])
    state['rail_state'] = parked(state)


def order(state, data):
    key = data['order_id']
    require(state['active'] == key and key is not None, 'NO_MATCHING_ORDER')
    return state['orders'][key]


def start(state, data):
    key, target = data['order_id'], data['target']
    config = state['rail_config']
    require(target in (0, config['length']), 'TARGET_ENDPOINT')
    require(state['active'] is None and key not in state['orders'], 'ORDER_EXISTS')
    reasons = gates(state)
    if reasons:
        raise Error(3, *reasons)
    require(any(x != target for x in state['position'].values()), 'ALREADY_AT_TARGET')
    item = dict(target=target, direction=1 if target else -1, status='ACTIVE', last_segment=0)
    state['orders'][key], state['active'], state['rail_state'] = item, key, 'TRAVELLING'
    return item.copy()


def move(state, action, data, version):
    item = order(state, data)
    correction = action == 'align'
    require(data['segment'] == item['last_segment']+1, 'SEGMENT_SEQUENCE')
    require(item['status'] == ('SUSPENDED' if correction else 'ACTIVE'), 'ORDER_STATUS')
    if correction:
        incident = state['open'].get('DRIVE')
        require(incident and incident['generation'] == data['generation'], 'INCIDENT_GENERATION', 4)
        require(state['drive']['located'] and state['drive']['repaired'], 'DRIVE_EVIDENCE')
    reasons = gates(state, ignore_drive=correction)
    pos, delta, config = state['position'], data['delta'], state['rail_config']
    require(pos is not None, 'POSITION_UNKNOWN')
    direction = item['direction']
    end = {side: pos[side]+delta[side] for side in SIDES}
    before = direction*(pos['L']-pos['R'])
    after = direction*(end['L']-end['R'])
    if not any(delta.values()):
        reasons.append('ZERO_MOVE')
    for side in SIDES:
        step = delta[side]
        if step*direction < 0 or abs(step) > config['fast_speed']:
            reasons.append(f'DIRECTION_OR_SPEED_{side}')
        if not 0 <= end[side] <= config['length']:
            reasons.append(f'RAIL_BOUNDS_{side}')
        if correction or min(pos[side], end[side]) <= config['slow_zone'] or max(
                pos[side], end[side]) >= config['length']-config['slow_zone']:
            if abs(step) > config['slow_speed']:
                reasons.append(f'SLOW_ZONE_{side}')
    if correction:
        if not (abs(after) < abs(before) and before*after >= 0
                and delta['L' if before > 0 else 'R'] == 0):
            reasons.append('ALIGN_LAGGING_ONLY')
    elif abs(after) > config['skew_limit'] or (before and abs(after) > abs(before)):
        reasons.append('SKEW_LIMIT')
    result = loads(state)
    traction = {side: config['mu']*result['reactions'][side] + config['skew_force']*max(Fraction(0), lead)
                if delta[side] else Fraction(0) for side, lead in zip(SIDES, (after, -after))}
    reasons.extend(f'TRACTION_{side}' for side in SIDES if traction[side] > config['drive_limit'][side])
    trial = dict(candidate=end, skew=abs(after), traction=traction, loads=result)
    if reasons:
        raise Error(3, *reasons, **trial)
    actual = data['actual'] if action == 'interrupt' else delta
    if actual is not None:
        require(all(0 <= actual[side]*direction <= delta[side]*direction for side in SIDES), 'ACTUAL_RANGE')
    position = None if actual is None else {side: pos[side]+actual[side] for side in SIDES}
    row = dict(**trial, order_id=data['order_id'], segment=data['segment'], version=version,
               action=action, before=pos, planned=delta, actual=actual, position=position)
    state['segments'][str(version)] = row
    state['position'], item['last_segment'] = position, data['segment']
    if action == 'interrupt':
        state['drive'] = dict(segment_version=version, located=False, repaired=False)
        item['status'], state['rail_state'] = 'SUSPENDED', 'FAULT' if not at_end(state) else 'AT_END'
    elif correction:
        state['rail_state'] = 'AT_END' if at_end(state) else 'FAULT'
    else:
        arrive(state, item)
    return row


def arrive(state, item):
    if all(x == item['target'] for x in state['position'].values()):
        item['status'], state['active'], state['rail_state'] = 'ARRIVED', None, 'AT_END'
    else:
        item['status'], state['rail_state'] = 'ACTIVE', 'TRAVELLING'


def locate(state, data):
    incident = state['open'].get('DRIVE')
    require(incident and incident['generation'] == data['generation'], 'INCIDENT_GENERATION', 4)
    drive = state['drive']
    row = state['segments'][str(drive['segment_version'])]
    position = data['position']
    # Once corrected, an old location cannot reset the committed alignment.
    require(state['orders'][row['order_id']]['last_segment'] == row['segment'], 'ALIGNMENT_ALREADY_RECORDED')
    require(all(position[side] == row['position'][side] for side in SIDES) if row['position'] is not None else
            all(min(row['before'][side], row['candidate'][side]) <= position[side] <=
                max(row['before'][side], row['candidate'][side]) for side in SIDES), 'LOCATION_RANGE')
    drive.update(located=True, repaired=data['repaired'])
    state['position'] = position
    state['rail_state'] = 'AT_END' if at_end(state) else 'FAULT'
    return dict(position=position, repaired=data['repaired'])


def resume(state, data):
    item = order(state, data)
    require(item['status'] == 'SUSPENDED', 'ORDER_STATUS')
    reasons = gates(state)
    if reasons:
        raise Error(3, *reasons)
    arrive(state, item)
    return item.copy()


def lock(state, action):
    demand = lock_loads(state)
    reasons = gates(state, moving=False)
    if not at_end(state) or state['rail_state'] == 'TRAVELLING':
        reasons.append('END_LOCK_POSITION')
    if any(row['excess'] is None or row['excess'] > 0 for row in demand.values()):
        reasons.append('LOCK_LOAD')
    if state['lock'] != ('ENGAGED' if action == 'unlock' else 'RELEASED'):
        reasons.append('LOCK_STATE')
    if action == 'unlock':
        speed = wind(state)
        if speed is None or speed > state['rail_config']['wind_limit']:
            reasons.append('WIND_UNKNOWN' if speed is None else 'WIND_LIMIT')
    if reasons:
        raise Error(3, *reasons, locks=demand)
    state['lock'] = 'ENGAGED' if action == 'lock' else 'RELEASED'
    return dict(lock=state['lock'], locks=demand)
