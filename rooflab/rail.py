"""Rail travel, axle reactions and paired end locks."""
import re
from fractions import Fraction
from . import membrane
from .model import Error, SIDES, require

# One movement second is split into four equal 0.25 s time slots; a side may
# stop or run at 1 or 2 m/s along the travel direction in each slot.
SLOT_COUNT = 4
SLOT_SECONDS = Fraction(1, 4)
SLOT_SPEEDS = (0, 1, 2)
SCHEDULE_RE = re.compile(r'L:([0-2]{4});R:([0-2]{4})')


def shared_power(state):
    """Optional joint-only shared supply limit in equivalent kN."""
    return state['rail_config'].get('shared_power')


def parse_schedule(token):
    match = SCHEDULE_RE.fullmatch(token or '')
    require(match is not None, 'INVALID_SCHEDULE', 2)
    left, right = match.groups()
    return {'L': tuple(int(d) for d in left), 'R': tuple(int(d) for d in right)}


def schedule_token(speeds):
    return 'L:' + ''.join(map(str, speeds['L'])) + ';R:' + ''.join(map(str, speeds['R']))


def _speed_sequences(total):
    """Slot speed tuples whose four slots cover exactly ``total`` m."""
    result = []

    def build(prefix, remaining):
        if len(prefix) == SLOT_COUNT:
            if remaining == 0:
                result.append(tuple(prefix))
            return
        for speed in SLOT_SPEEDS:
            build(prefix + [speed], remaining - speed)

    build([], total)
    return result


def _simulate(state, item, delta, speeds):
    """Validate one candidate schedule slot by slot.

    Returns the slot plan, or None with the first violated reasons. Reactions
    and the wet weight are frozen at segment start; moving-side demand follows
    the existing formula using the directed lead at the end of each slot.
    """
    config = state['rail_config']
    direction = item['direction']
    pos = dict(state['position'])
    result = loads(state)
    reactions = result['reactions']
    if result['overloaded']:
        return None, ['WHEEL_LOAD']
    start_skew = abs(pos['L'] - pos['R'])
    # If the segment already starts skewed, the lead must not widen en route;
    # an aligned start is only bound by the configured skew limit.
    skew_cap = min(config['skew_limit'], start_skew) if start_skew else config['skew_limit']
    slots, reasons = [], []
    peak_power = Fraction(0)
    for index in range(SLOT_COUNT):
        step = {side: direction * speeds[side][index] * SLOT_SECONDS for side in SIDES}
        end = {side: pos[side] + step[side] for side in SIDES}
        directed = direction * (end['L'] - end['R'])
        # Closed-interval slow-zone wording: touching the boundary counts.
        for side in SIDES:
            if speeds[side][index] > config['fast_speed']:
                reasons.append(f'DIRECTION_OR_SPEED_{side}')
            if not 0 <= end[side] <= config['length']:
                reasons.append(f'RAIL_BOUNDS_{side}')
            if (min(pos[side], end[side]) <= config['slow_zone'] or
                    max(pos[side], end[side]) >= config['length'] - config['slow_zone']):
                if speeds[side][index] > config['slow_speed']:
                    reasons.append(f'SLOW_ZONE_{side}')
        if abs(directed) > skew_cap:
            reasons.append('SKEW_LIMIT')
        leads = {'L': directed, 'R': -directed}
        traction = {side: (config['mu'] * reactions[side]
                           + config['skew_force'] * max(Fraction(0), leads[side]))
                    if speeds[side][index] else Fraction(0) for side in SIDES}
        for side in SIDES:
            if traction[side] > config['drive_limit'][side]:
                reasons.append(f'TRACTION_{side}')
        power = sum(traction.values())
        if power > shared_power(state):
            reasons.append('SHARED_POWER')
        peak_power = max(peak_power, power)
        slots.append(dict(slot=index, speeds={side: speeds[side][index] for side in SIDES},
                          step=step, end=end, skew=abs(directed),
                          traction=traction, power=power))
        pos = end
    if reasons:
        return None, list(dict.fromkeys(reasons))
    return dict(speeds=speeds, slots=slots, peak_power=peak_power,
                correction_window=correction_window(speeds)), []


def correction_window(speeds):
    """Total slot time, in seconds, where the two sides sit at different positions."""
    pos = {'L': Fraction(0), 'R': Fraction(0)}
    window = Fraction(0)
    for index in range(SLOT_COUNT):
        start_aligned = pos['L'] == pos['R']
        for side in SIDES:
            pos[side] += speeds[side][index] * SLOT_SECONDS
        if not (start_aligned and pos['L'] == pos['R']):
            window += SLOT_SECONDS
    return window


def search_schedules(state, item, delta):
    """Enumerate every feasible one-second schedule for the requested deltas."""
    config = state['rail_config']
    require(shared_power(state) is not None, 'SHARED_POWER_NOT_CONFIGURED')
    direction = item['direction']
    # Slot speeds run along the travel direction; convert the signed request
    # into forward slot totals and reject anything against the trip.
    totals = {}
    for side in SIDES:
        require(delta[side] * direction >= 0, 'DELTA_NOT_SCHEDULABLE', 2)
        totals[side] = int(delta[side] * direction * 4)
        require(delta[side] * direction * 4 == totals[side]
                and 0 <= totals[side] <= 2 * SLOT_COUNT, 'DELTA_NOT_SCHEDULABLE', 2)
    options = {side: _speed_sequences(totals[side]) for side in SIDES}
    found = []
    for left in options['L']:
        for right in options['R']:
            speeds = {'L': left, 'R': right}
            plan, reasons = _simulate(state, item, delta, speeds)
            if plan is not None:
                found.append(plan)
    # Default choice: smallest random-outage correction window first, then the
    # lowest supply peak, then the gentlest slot speed, then a stable token.
    found.sort(key=lambda plan: (plan['correction_window'], plan['peak_power'],
                                 max(max(plan['speeds']['L']), max(plan['speeds']['R'])),
                                 schedule_token(plan['speeds'])))
    return found


def query_schedule(state, data):
    """Read-only feasibility query; it never consumes a segment number."""
    item = order(state, data)
    require(item['status'] == 'ACTIVE', 'ORDER_STATUS')
    reasons = gates(state)
    if reasons:
        raise Error(3, *reasons)
    found = search_schedules(state, item, data['delta'])
    plans = []
    for plan in found:
        plans.append(dict(schedule=schedule_token(plan['speeds']),
                          peak_power=plan['peak_power'],
                          correction_window=plan['correction_window'],
                          slots=plan['slots']))
    return dict(delta=data['delta'], shared_power=shared_power(state),
                recommended=plans[0]['schedule'] if plans else None,
                basis=('CORRECTION_WINDOW_FIRST', 'PEAK_POWER_SECOND'),
                schedules=plans)


def prefix_travel(plan, direction, cut_time):
    """Distance actually covered by each side along the trip up to cut_time (s)."""
    require(0 <= cut_time <= 1, 'CUT_TIME_RANGE')
    whole = int(cut_time / SLOT_SECONDS)
    fraction = (cut_time - whole * SLOT_SECONDS) / SLOT_SECONDS
    travel = {}
    for side in SIDES:
        covered = sum(plan['speeds'][side][:whole]) * SLOT_SECONDS
        if whole < SLOT_COUNT:
            covered += plan['speeds'][side][whole] * SLOT_SECONDS * fraction
        travel[side] = direction * covered
    return travel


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
    if shared_power(state) is not None and not correction:
        return settle_shared(state, action, data, version, item)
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
    # Alignment on a shared-supply bench still settles through the one-drive
    # path, but the common feed cannot be bypassed either.
    cap = shared_power(state)
    if cap is not None and sum(traction.values()) > cap:
        reasons.append('SHARED_POWER')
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


def settle_shared(state, action, data, version, item):
    """Settle a shared-supply segment against a named, re-validated schedule."""
    require(action in ('step', 'interrupt'), 'ORDER_STATUS')
    reasons = gates(state)
    pos, delta, config = state['position'], data['delta'], state['rail_config']
    require(pos is not None, 'POSITION_UNKNOWN')
    if not any(delta.values()):
        reasons.append('ZERO_MOVE')
    token = data.get('schedule')
    require(token is not None, 'SCHEDULE_REQUIRED')
    speeds = parse_schedule(token)
    direction = item['direction']
    requested = {side: sum(speeds[side]) * SLOT_SECONDS for side in SIDES}
    if any(delta[side] != direction * requested[side] for side in SIDES):
        reasons.append('SCHEDULE_DELTA_MISMATCH')
    if any(delta[side] * direction < 0 for side in SIDES):
        reasons.append('DIRECTION_OR_SPEED_L' if delta['L'] * direction < 0 else 'DIRECTION_OR_SPEED_R')
    plan, blocked = _simulate(state, item, delta, speeds)
    if plan is None:
        reasons.extend(blocked)
    trial = dict(schedule=token, delta=delta,
                 traction={side: max((slot['traction'][side] for slot in plan['slots']),
                                     default=Fraction(0)) for side in SIDES}
                 if plan is not None else None,
                 peak_power=plan['peak_power'] if plan is not None else None,
                 loads=loads(state))
    if reasons:
        raise Error(3, *list(dict.fromkeys(reasons)), **trial)
    end = plan['slots'][-1]['end']
    trial = dict(candidate=end, skew=plan['slots'][-1]['skew'],
                 traction={side: max(slot['traction'][side] for slot in plan['slots']) for side in SIDES},
                 peak_power=plan['peak_power'], schedule=token,
                 correction_window=plan['correction_window'], slots=plan['slots'], loads=trial['loads'])
    cut_time = data.get('cut_time') if action == 'interrupt' else None
    if action == 'interrupt':
        require(cut_time is not None, 'CUT_TIME_REQUIRED')
        prefix = prefix_travel(plan, direction, cut_time)
        actual = data['actual']
        if actual is not None and any(actual[side] != prefix[side] for side in SIDES):
            # An incompatible measured displacement rejects the whole report:
            # position, segment number and incidents stay untouched.
            raise Error(3, 'ACTUAL_PREFIX_CONFLICT', cut_time=cut_time, prefix=prefix, **trial)
        actual = prefix
    else:
        actual = delta
    if actual is not None:
        require(all(0 <= actual[side]*direction <= delta[side]*direction for side in SIDES), 'ACTUAL_RANGE')
    position = None if actual is None else {side: pos[side]+actual[side] for side in SIDES}
    row = dict(**trial, order_id=data['order_id'], segment=data['segment'], version=version,
               action=action, before=pos, planned=delta, actual=actual, position=position)
    if cut_time is not None:
        row['cut_time'] = cut_time
    state['segments'][str(version)] = row
    state['position'], item['last_segment'] = position, data['segment']
    if action == 'interrupt':
        state['drive'] = dict(segment_version=version, located=False, repaired=False)
        item['status'], state['rail_state'] = 'SUSPENDED', 'FAULT' if not at_end(state) else 'AT_END'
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
