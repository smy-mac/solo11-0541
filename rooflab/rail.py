"""Rail travel, axle reactions and paired end locks."""
from copy import deepcopy
from fractions import Fraction
from . import membrane, storm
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


def evaluate_move_rules(state, direction, delta, *, correction=False, position=None):
    """Check one one-second displacement against every original rail rule.

    Pure: evaluates against ``state`` without mutating it.  ``position``
    overrides the starting coordinate for slot-planning BFS nodes (the
    simulation state only carries the booked water/weather account).  The
    committed ``move`` entry and the planner share this exact path so
    planning never uses a looser rule set than execution.
    """
    config = state['rail_config']
    pos = dict(state['position'] if position is None else position)
    reasons = gates(state, ignore_drive=correction)
    end = {side: pos[side] + delta[side] for side in SIDES}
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
    meta = dict(before=pos, end=end, before_skew=before, after_skew=after)
    return reasons, trial, meta


def move(state, action, data, version):
    item = order(state, data)
    correction = action == 'align'
    require(data['segment'] == item['last_segment']+1, 'SEGMENT_SEQUENCE')
    require(item['status'] == ('SUSPENDED' if correction else 'ACTIVE'), 'ORDER_STATUS')
    if correction:
        incident = state['open'].get('DRIVE')
        require(incident and incident['generation'] == data['generation'], 'INCIDENT_GENERATION', 4)
        require(state['drive']['located'] and state['drive']['repaired'], 'DRIVE_EVIDENCE')
    require(state['position'] is not None, 'POSITION_UNKNOWN')
    reasons, trial, meta = evaluate_move_rules(state, item['direction'], data['delta'],
                                               correction=correction)
    end = meta['end']
    if reasons:
        raise Error(3, *reasons, **trial)
    if action == 'step':
        enforce_slot_margin(state, item, data, end)
    actual = data['actual'] if action == 'interrupt' else data['delta']
    if actual is not None:
        require(all(0 <= actual[side]*item['direction'] <= data['delta'][side]*item['direction'] for side in SIDES), 'ACTUAL_RANGE')
    position = None if actual is None else {side: state['position'][side]+actual[side] for side in SIDES}
    row = dict(**trial, order_id=data['order_id'], segment=data['segment'], version=version,
               action=action, before=state['position'], planned=data['delta'], actual=actual, position=position)
    state['segments'][str(version)] = row
    state['position'], item['last_segment'] = position, data['segment']
    if action == 'step' and item.get('arrangement') is not None:
        item['slot_used'] = item.get('slot_used', 0) + 1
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


def endpoint_key(config, target):
    return '0' if target == 0 else str(config['length'])


def _forecast_layers(state, slots):
    """One throwaway simulation snapshot per slot boundary.

    Zone water and wind evolve only through the forecast beats annotated
    before a slot, so that evolution is choice-independent and is computed
    once here with the real storm/membrane arithmetic.  The live state is
    never touched.
    """
    layers = [deepcopy(state)]
    for index, slot in enumerate(slots, start=1):
        sim = deepcopy(layers[-1])
        forecast = slot.get('forecast')
        if forecast is not None:
            beat = sim['beat'] + 1
            if state.get('mode') == 'joint' and 'membrane_config' in sim:
                storm.tick(sim, dict(beat=beat, wind=forecast['wind'], rain=forecast['rain']),
                           900000 + index)
            else:
                sim['weather'][str(beat)] = dict(wind=forecast['wind'], version=900000 + index)
                sim['beat'] = beat
        layers.append(sim)
    return layers


def _reconstruct(parents, key):
    chain = []
    while parents[key] is not None:
        previous, choice, second, detail = parents[key]
        chain.append(dict(second=second, magnitudes=choice, **detail))
        key = previous
    chain.reverse()
    return chain


def find_completion(state, target, slots, start_position=None):
    """BFS over the per-second amplitude menus toward one endpoint.

    Each slot lets both sides independently pick one listed magnitude; the
    signed displacement follows the chosen endpoint direction.  A joint
    (0, 0) choice is a wait: it consumes the second but records no segment.
    Every transition is judged by ``evaluate_move_rules`` on the water/weather
    account of that slot, so wheel reactions and traction are recomputed per
    second rather than frozen at period start.  Both sides must reach the
    endpoint together; a one-sided arrival is never a solution.

    Returns ``dict(earliest, arrangement)`` or ``None`` when the endpoint is
    unreachable within the supplied slots.  Pure: the input state is copied.
    """
    config = state['rail_config']
    direction = 1 if target == config['length'] else -1
    start = dict(state['position'] if start_position is None else start_position)
    if all(start[side] == target for side in SIDES):
        return dict(earliest=0, arrangement=[])
    layers = _forecast_layers(state, slots)
    start_key = tuple(start[side] for side in SIDES)
    parents = {start_key: None}
    frontier = {start_key}
    for second, slot in enumerate(slots, start=1):
        sim = layers[second]
        menus = slot['amplitudes']
        next_frontier = set()
        for key in frontier:
            position = dict(zip(SIDES, key))
            for magnitude_l in menus:
                for magnitude_r in menus:
                    magnitudes = {'L': magnitude_l, 'R': magnitude_r}
                    if magnitude_l == 0 and magnitude_r == 0:
                        reasons = gates(sim)
                        after = direction*(position['L']-position['R'])
                        detail = dict(wait=True, delta={s: Fraction(0) for s in SIDES},
                                      position=dict(position), skew=abs(after),
                                      traction={s: Fraction(0) for s in SIDES})
                    else:
                        delta = {side: direction*magnitudes[side] for side in SIDES}
                        reasons, trial, meta = evaluate_move_rules(sim, direction, delta,
                                                                   position=position)
                        detail = dict(wait=False, delta=delta, position=trial['candidate'],
                                      skew=trial['skew'], traction=trial['traction'])
                    if reasons:
                        continue
                    end_key = tuple(detail['position'][side] for side in SIDES)
                    if end_key not in parents:
                        parents[end_key] = (key, magnitudes, second, detail)
                    next_frontier.add(end_key)
                    if all(detail['position'][side] == target for side in SIDES):
                        return dict(earliest=second, arrangement=_reconstruct(parents, end_key))
        frontier = next_frontier
        if not frontier:
            return None
    return None


def inquire(state, slots):
    """Read-only period inquiry: earliest handover second and a replayable
    per-second arrangement for every reachable endpoint.  Moves nothing."""
    require('rail_config' in state and state.get('position') is not None, 'POSITION_UNKNOWN')
    config = state['rail_config']
    endpoints = {}
    for target in (0, config['length']):
        found = find_completion(state, target, slots)
        key = endpoint_key(config, target)
        if found is None:
            endpoints[key] = dict(target=target, reachable=False, earliest_second=None, arrangement=[])
        else:
            endpoints[key] = dict(target=target, reachable=True,
                                  earliest_second=found['earliest'], arrangement=found['arrangement'])
    active = state.get('active')
    active_item = state.get('orders', {}).get(active) if active else None
    original_target = active_item['target'] if active_item else None
    ranked = []
    for target in (0, config['length']):
        report = endpoints[endpoint_key(config, target)]
        if report['reachable']:
            keeps_original = original_target is not None and target == original_target
            ranked.append((report['earliest_second'], 0 if keeps_original else 1, target))
    # Stable default: fastest joint handover; equal seconds keep the original
    # destination first; endpoint order is the final deterministic tie-break.
    default_target = min(ranked, key=lambda item: (item[0], item[1], endpoint_key(config, item[2]))) [2] \
        if ranked else None
    return dict(active_order=active, original_target=original_target,
                default_target=default_target,
                default_rule='EARLIEST_HANDOVER_TIE_KEEP_ORIGINAL',
                endpoints=endpoints, slots=slots, gates=gates(state), wind=wind(state),
                position=dict(state['position']), water=dict(state.get('water', {})))


# Natural Python entry name for the read-only 查期 (CLI: ``rail plan``).
plan = inquire


def enforce_slot_margin(state, item, data, end):
    """Gate a normal step against the confirmed slot arrangement.

    A step must first be a legal move under the original rules and pick
    amplitudes from the current second's menu.  Afterwards there must still
    be a joint completion inside the seconds left in the confirmed route's
    committed deadline, recomputed from the booked water/position account.
    Rejection raises before any position, segment or slot counter advances.
    """
    arrangement = item.get('arrangement')
    if arrangement is None:
        return
    slots = arrangement['slots']
    used = item.get('slot_used', 0)
    deadline = arrangement['deadline']
    require(used < len(slots) and used + 1 <= deadline, 'SLOT_EXHAUSTED', 3,
            slot=used + 1, deadline=deadline)
    slot = slots[used]
    menu = set(slot['amplitudes'])
    for side in SIDES:
        if abs(data['delta'][side]) not in menu:
            raise Error(3, 'SLOT_AMPLITUDE', slot=used + 1, side=side,
                        amplitude=str(data['delta'][side]),
                        menu=[str(value) for value in slot['amplitudes']])
    if all(end[side] == item['target'] for side in SIDES):
        return
    remaining_seconds = deadline - (used + 1)
    candidate = {side: end[side] for side in SIDES}
    if remaining_seconds <= 0:
        raise Error(3, 'SLOT_MARGIN', slot=used + 1, remaining_seconds=0, candidate=candidate)
    tail = slots[used + 1:deadline]
    if find_completion(state, item['target'], tail, start_position=end) is None:
        raise Error(3, 'SLOT_MARGIN', 'NO_COMPLETION_IN_SLOTS', slot=used + 1,
                    remaining_seconds=remaining_seconds, candidate=candidate,
                    remaining_slots=len(tail))


def reroute(state, data):
    """Confirmed in-transit re-routing (the committed 改派手续).

    Recomputes both-end feasibility from the current booked account.  Keeping
    the original target only attaches the slot budget to the existing order
    (order id and segment numbering continue).  Switching to the opposite end
    closes the original order's walking qualification in this same transaction
    and lets a new order id take over the current position, preserving the
    old target, its segment record and the two-order handover link.  The
    acceptance itself never moves the roof or adds a segment.
    """
    key = data['order_id']
    item = state['orders'].get(key)
    require(state.get('active') == key and item is not None, 'NO_MATCHING_ORDER')
    require(item.get('status') == 'ACTIVE', 'ORDER_STATUS')
    gate_reasons = gates(state)
    require(not gate_reasons, 'REROUTE_GATE', 3, reasons=gate_reasons)
    config = state['rail_config']
    target = data['target']
    require(target in (0, config['length']), 'TARGET_ENDPOINT')
    slots = data['slots']
    inquiry = inquire(state, slots)
    report = inquiry['endpoints'][endpoint_key(config, target)]
    require(report['reachable'] and report['earliest_second'] > 0,
            'REROUTE_TARGET_UNREACHABLE', 3, inquiry=inquiry,
            requested=endpoint_key(config, target))
    deadline = report['earliest_second']
    plan = report['arrangement']
    arrangement = dict(slots=slots, target=target, deadline=deadline, plan=plan,
                       default_target=inquiry['default_target'])
    new_id = data['new_order_id']
    at = {side: state['position'][side] for side in SIDES}
    if target == item['target']:
        require(new_id is None, 'REROUTE_CONTINUE_WITHOUT_NEW_ORDER', 3)
        item['arrangement'] = arrangement
        item['slot_used'] = 0
        return dict(mode='CONTINUE', order_id=key, target=target, deadline=deadline,
                    default_target=inquiry['default_target'], arrangement=plan,
                    handover=None)
    require(new_id, 'NEW_ORDER_ID_REQUIRED', 2)
    require(new_id != key and new_id not in state['orders'], 'ORDER_EXISTS')
    item['status'] = 'HANDED_OVER'
    item['handover'] = dict(to_order=new_id, at=at)
    new_item = dict(target=target, direction=1 if target == config['length'] else -1,
                    status='ACTIVE', last_segment=0, slot_used=0, arrangement=arrangement,
                    handover=dict(from_order=key, at=at))
    state['orders'][new_id] = new_item
    state['active'] = new_id
    state['rail_state'] = 'TRAVELLING'
    return dict(mode='TURNBACK', old_order=key, new_order=new_id, target=target,
                deadline=deadline, default_target=inquiry['default_target'],
                arrangement=plan, handover=dict(from_order=key, to_order=new_id, at=at))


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
