"""Apply accepted observations to linked control gates and incident generations."""
from . import membrane, rail, storm
from .model import Error, require


def setup(mode, data):
    state = dict(mode=mode, open={}, incidents={}, references={}, observations={}, evidence={})
    if mode in ('membrane', 'joint'):
        configs = data['membrane_config']
        require(configs['1']['q'] == configs['2']['q'], 'SHARED_WATER_LOAD_COEFFICIENT', 2)
        state.update(membrane_config=data['membrane_config'], temperatures=data['temperatures'],
                     water=data['water'], frames={})
        membrane.refresh(state, 1)
    if mode in ('storm', 'joint'):
        storm.setup(state, data)
    if mode in ('rail', 'joint'):
        rail.setup(state, data)
    return state


def record_incident(state, reason, version, detail):
    incident = state['open'].get(reason)
    if incident is None:
        history = state['incidents'].setdefault(reason, [])
        incident = dict(generation=len(history)+1, opened=version, closed=None, evidence=[])
        history.append(incident)
        state['open'][reason] = incident
    incident['evidence'].append(dict(version=version, detail=detail))


def project(state, action, version, result):
    observations = {}
    refs = state['references']
    setup_action = action.endswith('.setup')
    water_changed = setup_action or action in ('storm.tick', 'storm.service', 'membrane.observe-water')
    frames_changed = water_changed or action in ('membrane.temperature', 'membrane.install')
    if 'frames' in state and frames_changed:
        frames = membrane.current(state)
        for cause, key, predicate in (
                ('SLACK', 'tension', lambda f,c: f < c['minimum']),
                ('SAG_CURRENT', 'sag', lambda f,c: f > c['max_sag'])):
            refs[cause] = version
            bad = {zone: f[key] for zone, f in frames.items() if f[key] is not None and
                   predicate(f[key], state['membrane_config'][zone])}
            if bad:
                observations[cause] = bad
        if action == 'storm.tick':
            refs['SAG_PEAK'] = version
            bad = {zone: f['peak'] for zone, f in frames.items() if f['peak'] is not None and
                   f['peak'] > state['membrane_config'][zone]['max_sag']}
            if bad:
                observations['SAG_PEAK'] = bad
    if action == 'storm.tick':
        refs['OVERFLOW'] = version
        if result['spill']:
            observations['OVERFLOW'] = result['spill']
    if 'rail_config' in state:
        if water_changed:
            refs['WHEEL_LOAD'] = version
            weights = rail.loads(state)
            state['wheel_frames'][str(version)] = weights
            if weights['overloaded']:
                observations['WHEEL_LOAD'] = weights
        if water_changed or action in ('rail.lock', 'rail.unlock'):
            refs['LOCK_LOAD'] = version
            demand = rail.lock_loads(state)
            state['lock_frames'][str(version)] = dict(lock=state['lock'], wind=rail.wind(state), locks=demand)
            if state['lock'] == 'ENGAGED' and any(row['excess'] for row in demand.values()):
                observations['LOCK_LOAD'] = demand
        if action in ('rail.interrupt', 'rail.locate', 'rail.align'):
            refs['DRIVE'] = version
        if action == 'rail.interrupt':
            observations['DRIVE'] = result
    for cause, detail in observations.items():
        record_incident(state, cause, version, detail)
    if state.get('active') and state['orders'][state['active']]['status'] == 'ACTIVE' and rail.gates(state):
        state['orders'][state['active']]['status'] = 'SUSPENDED'
        state['rail_state'] = rail.parked(state)
    return list(observations)


def clear(state, action, data, version):
    incidents = data['incidents']
    require(incidents, 'EMPTY_CLEAR')
    allowed = {
        'rail': set(('DRIVE', 'WHEEL_LOAD', 'LOCK_LOAD')),
        'membrane': set(('SLACK', 'SAG_CURRENT')),
        'storm': None,
    }[action.split('.')[0]]
    if state['mode'] == 'joint' and action == 'rail.clear':
        allowed = {'DRIVE'}
    require(allowed is None or set(incidents) <= allowed, 'INCIDENT_DOMAIN')
    for cause, item in incidents.items():
        incident = state['open'].get(cause)
        require(incident and incident['generation'] == item['generation'], 'INCIDENT_GENERATION', 4)
        reference = item['reference']
        require(reference == state['references'].get(cause) and reference > incident['evidence'][-1]['version'],
                'STALE_EVIDENCE')
        if cause in ('SLACK', 'SAG_CURRENT', 'SAG_PEAK'):
            key = 'tension' if cause == 'SLACK' else 'sag'
            for zone, frame in membrane.current(state).items():
                value, config = frame[key], state['membrane_config'][zone]
                require(value is not None and (value >= config['minimum'] if key == 'tension'
                        else value <= config['max_sag']), 'MEMBRANE_NOT_RECOVERED')
        if cause in ('SAG_PEAK', 'OVERFLOW'):
            tick = storm.latest_tick(state)
            require(state['gutter'] < state['gutter_config']['capacity'], 'GUTTER_FULL')
            if cause == 'SAG_PEAK':
                require(all(row['peak'] is not None and row['peak'] <= state['membrane_config'][zone]['max_sag']
                            for zone, row in tick['zones'].items()), 'PEAK_NOT_RECOVERED')
            else:
                require(not tick['spill'], 'OVERFLOW_NOT_RECOVERED')
        if cause == 'WHEEL_LOAD':
            require(not rail.loads(state)['overloaded'], 'WHEELS_NOT_RECOVERED')
        if cause == 'LOCK_LOAD':
            require(all(row['excess'] == 0 for row in rail.lock_loads(state).values()), 'LOCK_NOT_RECOVERED')
        if cause == 'DRIVE':
            drive, position = state['drive'], state['position']
            require(drive['located'] and drive['repaired'] and position is not None and
                    position['L'] == position['R'], 'DRIVE_NOT_RECOVERED')
    for cause in incidents:
        item = state['open'].pop(cause)
        item.update(closed=version, closing_reference=incidents[cause]['reference'])
    if 'DRIVE' in incidents:
        state['rail_state'] = rail.parked(state)
    return dict(cleared=incidents)


def apply(state, mode, action, data, version):
    domain, verb = action.split('.')
    require(mode == domain or (mode == 'joint' and action != 'membrane.observe-water'
                              and action != 'membrane.clear'), 'CASE_MODE')
    if verb == 'setup':
        require(state is None, 'CASE_EXISTS')
        state = setup(mode, data)
        result = dict(mode=mode)
    else:
        require(state is not None, 'CASE_UNKNOWN')
        if verb == 'clear':
            result = clear(state, action, data, version)
        elif domain == 'rail':
            if verb in ('step', 'align', 'interrupt'):
                result = rail.move(state, verb, data, version)
            elif verb in ('lock', 'unlock'):
                result = rail.lock(state, verb)
            else:
                result = getattr(rail, verb)(state, data)
        elif domain == 'storm':
            result = getattr(storm, verb)(state, data, version)
        elif domain == 'membrane':
            if verb in ('permit', 'install'):
                result = getattr(membrane, verb)(state, data)
            else:
                previous = state['observations'].get(verb, 0)
                require(data['observation'] > previous, 'LATE_OBSERVATION', 4)
                state['observations'][verb] = data['observation']
                key = 'temperatures' if verb == 'temperature' else 'water'
                state[key] = data[key]
                membrane.refresh(state, version)
                result = membrane.current(state)
        else:
            raise Error(2, 'UNKNOWN_ACTION')
    if 'evidence_id' in data:
        state['evidence'][data['evidence_id']] = dict(version=version, action=action, source_id=data['source_id'])
    opened = project(state, action, version, result)
    return state, dict(result=result, incident_reasons=opened, references=state['references'].copy(),
                       rail_state=state.get('rail_state'), position=state.get('position'),
                       movement_blockers=rail.gates(state) if 'rail_config' in state else [],
                       wheels=state.get('wheel_frames', {}).get(str(version)),
                       locks=state.get('lock_frames', {}).get(str(version)))
