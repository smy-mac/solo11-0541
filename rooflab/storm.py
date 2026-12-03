"""Minute ledger and gutter inventory."""
from fractions import Fraction
from . import membrane
from .model import require


def setup(state, data):
    state.update(gutter_config=data['gutter_config'], gutter=data['gutter'],
                 weather={'0': dict(wind=data['wind'], version=1)}, beat=0, ledger={},
                 initial_water=data['gutter'] + sum(state.get('water', {}).values()))
    require(data['gutter'] <= data['gutter_config']['capacity'], 'INITIAL_OVER_CAPACITY')


def balance(state):
    rows = state['ledger'].values()
    result = {key: sum((row.get(key, 0) for row in rows), Fraction(0))
              for key in ('incoming', 'out', 'spill', 'removed')}
    result.update(initial=state['initial_water'], inventory=state['gutter'] + sum(state.get('water', {}).values()))
    result['balanced'] = result['initial'] + result['incoming'] == sum(
        result[key] for key in ('inventory', 'out', 'spill', 'removed'))
    return result


def tick(state, data, version):
    beat = data['beat']
    require(beat == state['beat'] + 1, 'BEAT_SEQUENCE')
    zones = {}
    if state['mode'] == 'joint':
        zones = membrane.rainfall(state, data['rain'])
        incoming = sum(row['incoming'] for row in zones.values())
        gutter_in = sum(row['out'] for row in zones.values())
        state['water'] = {key: row['after'] for key, row in zones.items()}
        membrane.refresh(state, version, {key: row['peak'] for key, row in zones.items()})
    else:
        incoming = gutter_in = data['inflow']
    before = state['gutter']
    total = before + gutter_in
    config = state['gutter_config']
    out = min(total, config['outflow'])
    spill = max(Fraction(0), total - out - config['capacity'])
    after = total - out - spill
    row = dict(beat=beat, before=before, gutter_in=gutter_in, incoming=incoming,
               out=out, spill=spill, after=after, zones=zones, version=version)
    state['ledger'][str(version)] = row
    state['gutter'], state['beat'] = after, beat
    state['weather'][str(beat)] = dict(wind=data['wind'], version=version)
    require(balance(state)['balanced'], 'WATER_BALANCE')
    return row


def service(state, data, version):
    require(state.get('rail_state') != 'TRAVELLING', 'MOVING')
    relevant = {'SLACK', 'SAG_CURRENT', 'SAG_PEAK', 'OVERFLOW', 'WHEEL_LOAD', 'LOCK_LOAD'}
    require(data['incidents'] == {reason: item['generation'] for reason, item in state['open'].items()
                                  if reason in relevant}, 'INCIDENT_GENERATION', 4)
    zones = data.get('zones', {})
    gutter = data['gutter']
    require(gutter + sum(zones.values()) > 0, 'EMPTY_SERVICE')
    require(gutter <= state['gutter'] and all(amount <= state['water'][key]
            for key, amount in zones.items()), 'INSUFFICIENT_WATER')
    before = state['gutter']
    state['gutter'] -= gutter
    for key, amount in zones.items():
        state['water'][key] -= amount
    membrane.refresh(state, version)
    row = dict(before=before, after=state['gutter'], gutter=gutter, zones=zones,
               removed=gutter + sum(zones.values()), version=version)
    state['ledger'][str(version)] = row
    require(balance(state)['balanced'], 'WATER_BALANCE')
    return row


def latest_tick(state):
    return next((row for row in reversed(list(state.get('ledger', {}).values())) if 'beat' in row), None)
