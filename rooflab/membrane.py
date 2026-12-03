"""Thermal and hydraulic decisions for each membrane zone."""
from fractions import Fraction
from .model import ZONES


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
