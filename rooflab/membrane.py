"""Thermal and hydraulic decisions for each membrane zone."""
from copy import deepcopy
from fractions import Fraction
from .model import ZONES, require


def frame(config, temperature, water, peak=None):
    extension = tension = sag = None
    if temperature is not None:
        extension = config['length'] * config['alpha'] * (temperature - config['reference'])
        tension = max(Fraction(0), config['tension'] - config['stiffness'] * extension)
        sag = deflection(config, tension, water)
    reasons = []
    if sag is None:
        reasons.append('UNKNOWN')
    if tension is not None and tension < config['minimum']:
        reasons.append('SLACK')
    if any(value is not None and value > config['max_sag'] for value in (sag, peak)):
        reasons.append('SAG_LIMIT')
    return dict(temperature=temperature, water=water, extension=extension, tension=tension,
                sag=sag, peak=peak, state=reasons[0] if reasons else 'OK', reasons=reasons)


def deflection(config, tension, volume):
    return (config['base'] + config['q'] * volume) / tension if tension else None


def refresh(state, version, peaks=None):
    if 'membrane_config' not in state:
        return
    current = {key: frame(config, state['temperatures'][key], state['water'][key],
                          peaks[key] if peaks is not None else None)
               for key, config in state['membrane_config'].items()}
    state['frames'][str(version)] = current
    state['frame_version'] = version


def current(state):
    return state['frames'][str(state['frame_version'])]


def rainfall(state, rain):
    result = {}
    for key in ZONES:
        config = state['membrane_config'][key]
        before = state['water'][key]
        incoming = rain[key] * config['area']
        total = before + incoming
        tension = current(state)[key]['tension']
        peak = deflection(config, tension, total)
        out = min(total, max(Fraction(0), config['drain'] - config['beta'] * peak)) if peak is not None else Fraction(0)
        result[key] = dict(before=before, rain=rain[key], incoming=incoming, peak=peak,
                           out=out, after=total-out, sag=deflection(config, tension, total-out),
                           frame_version=state['frame_version'])
    return result


# ---------------------------------------------------------------------------
# 试雨前张拉选档：对整个分雨比例区间 [0, 1] 的精确离线联合演算
# ---------------------------------------------------------------------------

def _trial_state(state, increments):
    """从当前实况复制一份只用于试算的台架，不触碰任何历史帧或水账。"""
    trial = deepcopy(state)
    for key in ZONES:
        trial['membrane_config'][key]['tension'] += increments[key]
    refresh(trial, 0)
    return trial


def _mix(records, beat_index, ratio):
    return {key: (1-ratio) * records[0][beat_index][key] + ratio * records[1][beat_index][key]
            for key in ZONES}


def _zone_tag(total, config, peak):
    if total == 0:
        return 'E'
    return 'G' if config['drain'] - config['beta'] * peak > 0 else 'S'


def _tick_trace(trial, rain):
    """同一套台架公式下的一拍：膜区出水 -> 沟槽结算 -> 拍尾轮压。"""
    from . import rail
    zones = rainfall(trial, rain)
    gutter_in = sum(row['out'] for row in zones.values())
    trial['water'] = {key: row['after'] for key, row in zones.items()}
    before = trial['gutter']
    total = before + gutter_in
    config = trial['gutter_config']
    out = min(total, config['outflow'])
    spill = max(Fraction(0), total - out - config['capacity'])
    after = total - out - spill
    trial['gutter'] = after
    tags = {}
    for key, row in zones.items():
        tags[key] = _zone_tag(row['before'] + row['incoming'], trial['membrane_config'][key], row['peak'])
    tags['G'] = 'O' if total - config['outflow'] - config['capacity'] > 0 else 'N'
    return dict(rain=rain, zones=zones,
                gutter=dict(before=before, gutter_in=gutter_in, out=out, spill=spill, after=after, total=total),
                wheels=rail.loads(trial), tags=tags)


def _full_run(base, increments, records, winds, ratio):
    """从同一期初对单个分雨比例完整预演整轮试雨。"""
    trial = _trial_state(base, increments)
    beats = []
    for index, wind in enumerate(winds):
        trial['weather'][str(index+1)] = dict(wind=wind, version=0)
        beats.append(_tick_trace(trial, _mix(records, index, ratio)))
    trial['beat'] = len(winds)
    return trial, beats


def _root(left, right, value_left, value_right, target):
    """仿射量 v(r) 在 (left, right) 内等于 target 的严格内点根。"""
    if value_left == value_right:
        return None
    point = left + (target-value_left) * (right-left) / (value_right-value_left)
    if left < point < right:
        return point
    return None


def _branch_roots(grid, runs, winds, gutter_config):
    """找出各拍公式分支（区库存上限 E/G/S、沟槽溢流 O/N）的转折根。"""
    roots = set()
    for left, right in zip(grid, grid[1:]):
        run_a, run_b = runs[left], runs[right]
        for beat_index in range(len(winds)):
            for key in ZONES:
                row_a = run_a[1][beat_index]['zones'][key]
                row_b = run_b[1][beat_index]['zones'][key]
                tag_a = run_a[1][beat_index]['tags'][key]
                tag_b = run_b[1][beat_index]['tags'][key]
                cfg = run_a[0]['membrane_config'][key]
                total_a = row_a['before'] + row_a['incoming']
                total_b = row_b['before'] + row_b['incoming']
                cap_a = cfg['drain'] - cfg['beta'] * row_a['peak']
                cap_b = cfg['drain'] - cfg['beta'] * row_b['peak']
                points = []
                if tag_a == 'E' or tag_b == 'E':
                    points.append(_root(left, right, total_a, total_b, Fraction(0)))
                if 'G' in (tag_a, tag_b) or 'S' in (tag_a, tag_b):
                    points.append(_root(left, right, cap_a, cap_b, Fraction(0)))
                # G（出流受库存上限）与 S/E 的分界：总量恰好等于排放能力。
                if tag_a != tag_b or 'G' in (tag_a, tag_b):
                    points.append(_root(left, right, total_a-cap_a, total_b-cap_b, Fraction(0)))
                for point in points:
                    if point is not None:
                        roots.add(point)
            tag_a = run_a[1][beat_index]['tags']['G']
            tag_b = run_b[1][beat_index]['tags']['G']
            if tag_a != tag_b:
                excess_a = (run_a[1][beat_index]['gutter']['total']
                            - gutter_config['outflow'] - gutter_config['capacity'])
                excess_b = (run_b[1][beat_index]['gutter']['total']
                            - gutter_config['outflow'] - gutter_config['capacity'])
                point = _root(left, right, excess_a, excess_b, Fraction(0))
                if point is not None:
                    roots.add(point)
    return roots


def _limit_roots(grid, runs, winds, base, travel):
    """找出峰值、拍尾挠度、轮压、首段牵引触及限值的严格内点根。"""
    from . import rail
    roots = set()
    for left, right in zip(grid, grid[1:]):
        run_a, run_b = runs[left], runs[right]
        for beat_index in range(len(winds)):
            for key in ZONES:
                cfg = run_a[0]['membrane_config'][key]
                row_a = run_a[1][beat_index]['zones'][key]
                row_b = run_b[1][beat_index]['zones'][key]
                point = _root(left, right, row_a['peak'], row_b['peak'], cfg['max_sag'])
                if point is not None:
                    roots.add(point)
                point = _root(left, right, row_a['sag'], row_b['sag'], cfg['max_sag'])
                if point is not None:
                    roots.add(point)
            for side in ('L', 'R'):
                for wheel in ('front', 'rear'):
                    limit = base['rail_config']['wheel_limit'][side][wheel]
                    wa = run_a[1][beat_index]['wheels']['wheels'][side][wheel]
                    wb = run_b[1][beat_index]['wheels']['wheels'][side][wheel]
                    point = _root(left, right, wa, wb, limit)
                    if point is not None:
                        roots.add(point)
        if travel is not None:
            direction = 1 if travel['target'] == base['rail_config']['length'] else -1
            for side in ('L', 'R'):
                limit = base['rail_config']['drive_limit'][side]
                ta = rail.first_segment(run_a[0], side, direction)['traction']
                tb = rail.first_segment(run_b[0], side, direction)['traction']
                point = _root(left, right, ta, tb, limit)
                if point is not None:
                    roots.add(point)
    return roots


def _beat_violations(trial, beat):
    reasons = []
    for key in ZONES:
        config = trial['membrane_config'][key]
        row = beat['zones'][key]
        # 试算台架的配置张力已含预张力增量，并经同一热态公式折算为当前帧张力。
        tension = current(trial)[key]['tension']
        if tension < config['minimum']:
            reasons.append('SLACK')
        if row['peak'] is not None and row['peak'] > config['max_sag']:
            reasons.append('SAG_PEAK')
        if row['sag'] is not None and row['sag'] > config['max_sag']:
            reasons.append('SAG_LIMIT')
    if beat['gutter']['spill'] > 0:
        reasons.append('OVERFLOW')
    if beat['wheels']['overloaded']:
        reasons.append('WHEEL_LOAD')
    return reasons


def _travel_violation(trial, travel):
    from . import rail
    direction = 1 if travel['target'] == trial['rail_config']['length'] else -1
    if any(rail.first_segment(trial, side, direction)['feasible'] for side in ('L', 'R')):
        return []
    return ['NO_FIRST_SEGMENT']


def simulate(base, increments, records, winds, travel=None):
    """对全部分雨比例给出结论；网格覆盖每个公式分支转折与限值交点。"""
    grid = [Fraction(0), Fraction(1)]
    runs = {ratio: _full_run(base, increments, records, winds, ratio) for ratio in grid}
    for _ in range(128):
        roots = _branch_roots(grid, runs, winds, base['gutter_config'])
        grown = sorted(set(grid) | roots)
        for ratio in grown:
            if ratio not in runs:
                runs[ratio] = _full_run(base, increments, records, winds, ratio)
        grid = grown
        roots = _limit_roots(grid, runs, winds, base, travel)
        grown = sorted(set(grid) | roots)
        for ratio in grown:
            if ratio not in runs:
                runs[ratio] = _full_run(base, increments, records, winds, ratio)
        if grown == grid:
            break
        grid = grown
    # 限值交点本身取等号可通过，补违规一侧的中点作为严格内点见证。
    position = {ratio: index for index, ratio in enumerate(grid)}
    witnesses = set()
    for point in grid[1:-1]:
        index = position[point]
        for neighbour in (grid[index-1], grid[index+1]):
            if _knot_violations(runs[neighbour], travel):
                witnesses.add((point+neighbour)/2)
    for ratio in witnesses:
        runs[ratio] = _full_run(base, increments, records, winds, ratio)
    grid = sorted(set(grid) | witnesses)
    return dict(grid=grid, runs=runs)


def _knot_violations(run, travel):
    trial, beats = run
    reasons = []
    for beat in beats:
        reasons.extend(_beat_violations(trial, beat))
    if not reasons and travel is not None:
        reasons.extend(_travel_violation(trial, travel))
    return reasons


def _margins(analysis, base, winds, travel):
    from . import rail
    grid, runs = analysis['grid'], analysis['runs']
    margins = dict(tension={}, peak={}, sag={}, wheel=None, gutter=None, drive={'L': None, 'R': None})
    for key in ZONES:
        cfg = base['membrane_config'][key]
        sample = runs[grid[0]][0]
        tension = current(sample)[key]['tension']
        margins['tension'][key] = tension - cfg['minimum']
        margins['peak'][key] = min(cfg['max_sag'] - runs[ratio][1][beat]['zones'][key]['peak']
                                   for ratio in grid for beat in range(len(winds)))
        margins['sag'][key] = min(cfg['max_sag'] - runs[ratio][1][beat]['zones'][key]['sag']
                                  for ratio in grid for beat in range(len(winds)))
    margins['gutter'] = min(base['gutter_config']['capacity'] - runs[ratio][1][beat]['gutter']['after']
                            for ratio in grid for beat in range(len(winds)))
    margins['wheel'] = min(base['rail_config']['wheel_limit'][side][wheel]
                           - runs[ratio][1][beat]['wheels']['wheels'][side][wheel]
                           for ratio in grid for beat in range(len(winds))
                           for side in ('L', 'R') for wheel in ('front', 'rear'))
    if travel is not None:
        direction = 1 if travel['target'] == base['rail_config']['length'] else -1
        for side in ('L', 'R'):
            headrooms = [rail.first_segment(runs[ratio][0], side, direction)['headroom'] for ratio in grid]
            margins['drive'][side] = dict(feasible=all(value >= 0 for value in headrooms),
                                          headroom=min(headrooms))
    return margins


def _candidate_options(data):
    choices = []
    for first in data['options']['1']:
        for second in data['options']['2']:
            increments = {'1': first, '2': second}
            if sum(increments.values()) <= data['total']:
                choices.append(increments)
    require(choices, 'NO_GEAR_CANDIDATE', 2)
    return sorted(choices, key=lambda item: (item['1'], item['2']))


def _joint_idle(state):
    require(state.get('mode') == 'joint', 'CASE_MODE', 2)
    require(state.get('active') is None, 'ACTIVE_TRAVEL')
    require(state['lock'] == 'RELEASED', 'LOCK_ENGAGED')
    require(not state.get('open'), 'OPEN_INCIDENT')


def _validate_permit_request(state, data):
    _joint_idle(state)
    require(all(state['temperatures'][key] is not None for key in ZONES), 'TEMPERATURE_UNKNOWN')
    records = data['records']
    beats = len(records[0])
    require(1 <= beats and len(records[1]) == beats
            and all(set(beat) == set(ZONES) for record in records for beat in record),
            'INVALID_RECORDS', 2)
    require(len(data['winds']) == beats, 'WIND_BEAT_MISMATCH', 2)
    return records, beats


def permit(state, data):
    """试雨前张拉选档签单：只试算，不装档、不记水账。"""
    records, beats = _validate_permit_request(state, data)
    require(data['permit_id'] not in state.get('permits', {}), 'PERMIT_EXISTS', 4)
    travel = data.get('travel')
    accepted, rejected = [], []
    for increments in _candidate_options(data):
        analysis = simulate(state, increments, records, data['winds'], travel)
        first_failure = None
        for ratio in analysis['grid']:
            reasons = _knot_violations(analysis['runs'][ratio], travel)
            if reasons:
                bad_index = next((index for index in range(beats)
                                  if _beat_violations(analysis['runs'][ratio][0],
                                                      analysis['runs'][ratio][1][index])), None)
                if bad_index is None:
                    first_failure = dict(ratio=ratio, beat=None, reasons=reasons, gutter=None, zones=None)
                else:
                    first_failure = dict(ratio=ratio, beat=bad_index+1, reasons=reasons,
                                         gutter=analysis['runs'][ratio][1][bad_index]['gutter'],
                                         zones=analysis['runs'][ratio][1][bad_index]['zones'])
                break
        if first_failure is None:
            margins = _margins(analysis, state, data['winds'], travel)
            accepted.append(dict(increments=increments, margins=margins,
                                 feasible_sides=[side for side in ('L', 'R')
                                                 if travel is None or margins['drive'][side]['feasible']],
                                 grid=analysis['grid']))
        else:
            rejected.append(dict(increments=increments, witness=first_failure))
    recommendation = _recommend(accepted, travel) if accepted else None
    record = dict(permit_id=data['permit_id'], basis_frame=state['frame_version'], basis_beat=state['beat'],
                  options=data['options'], total=data['total'], records=records, winds=data['winds'],
                  travel=travel, accepted=[{key: value for key, value in item.items() if key != 'grid'}
                                           for item in accepted],
                  grids={dump_key(item['increments']): item['grid'] for item in accepted},
                  rejected=rejected, recommendation=recommendation, installed=None)
    state.setdefault('permits', {})[data['permit_id']] = record
    return dict(permit_id=data['permit_id'], basis_frame=state['frame_version'], basis_beat=state['beat'],
                accepted=record['accepted'], grids=record['grids'], rejected=rejected,
                recommendation=recommendation, decision='ISSUED' if accepted else 'NO_FIT')


def dump_key(increments):
    return f"{increments['1']},{increments['2']}"


def _recommend(accepted, travel):
    """稳定默认依据：可行侧中的最低驱动余量最大者；并列时两侧皆可、沟槽余量、较小总增量。"""
    def headroom(item, side):
        info = item['margins']['drive'][side]
        return info['headroom'] if info is not None and info['feasible'] else Fraction(-10**9)

    def rank(item):
        if travel is None:
            both = 0
            worst_drive = Fraction(0)
        else:
            feasible = [item['margins']['drive'][side]['feasible'] for side in ('L', 'R')]
            both = 0 if all(feasible) else 1
            worst_drive = min(headroom(item, side) for side in ('L', 'R')
                              if item['margins']['drive'][side]['feasible'])
        return (-worst_drive, both, -item['margins']['gutter'],
                item['increments']['1']+item['increments']['2'],
                item['increments']['1'], item['increments']['2'])
    chosen = min(accepted, key=rank)
    return dict(increments=chosen['increments'], rule='max_min_drive_headroom_then_both_sides')


def install(state, data):
    """凭有效签单装档：更新实际膜面帧，保留历史帧与水量分录。"""
    _joint_idle(state)
    permit_record = state.get('permits', {}).get(data['permit_id'])
    require(permit_record is not None, 'PERMIT_UNKNOWN', 4)
    require(permit_record['basis_frame'] == state['frame_version']
            and permit_record['basis_beat'] == state['beat'], 'PERMIT_BASIS_STALE', 3)
    selection = data['selection']
    fitting = [item['increments'] for item in permit_record['accepted']]
    require(selection in fitting, 'GEAR_NOT_PERMITTED', 3)
    if permit_record['installed'] is not None:
        require(selection == permit_record['installed']['selection'], 'PERMIT_ALREADY_INSTALLED', 4)
        return permit_record['installed']['receipt']
    for key in ZONES:
        state['membrane_config'][key]['tension'] += selection[key]
    refresh(state, state['frame_version']+1)
    receipt = dict(permit_id=data['permit_id'], selection=selection, frame_version=state['frame_version'],
                   tension={key: current(state)[key]['tension'] for key in ZONES})
    permit_record['installed'] = dict(selection=selection, frame_version=state['frame_version'], receipt=receipt)
    return receipt
