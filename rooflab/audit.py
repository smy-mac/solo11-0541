"""Replay committed facts and compare the resulting business projections."""
import json
from . import coordination, membrane, rail, storm
from .input import schema
from .model import Error, dump, fields, require
from .store import TABLES, business_keys, decode, projection


def audit(store, case_id):
    store.check()
    store.db.execute('BEGIN')
    try:
        return compare(store, case_id)
    finally:
        store.db.rollback()


def compare(store, case_id):
    case = store.case(case_id)
    require(case is not None, 'CASE_UNKNOWN')
    state, last = None, 0
    differences = []
    expected_keys = set()
    for row in store.db.execute('SELECT * FROM facts WHERE case_id=? ORDER BY version', (case_id,)):
        version, action = row['version'], row['action']
        try:
            require(version == last+1 and (version != 1 or action.endswith('.setup')), 'FACT_SEQUENCE')
            action_schema = schema(action, case['mode'], stored=True)
            data = action_schema(json.loads(row['data'])) if action == 'membrane.permit' \
                else fields(json.loads(row['data']), action_schema)
            state, quantities = coordination.apply(state, case['mode'], action, data, version)
            expected_keys.update((kind, key, version) for kind, key in business_keys(action, data))
            expected = dict(case_id=case_id, action=action, version_before=last, version_after=version,
                            evidence=data.get('evidence_id'), commit=version, code=0,
                            decision='ACCEPTED', reasons=[], quantities=quantities)
            if json.loads(row['receipt']) != json.loads(dump(expected)):
                differences.append(dict(path=f'facts/{version}/receipt', expected=expected))
        except (Error, ValueError, KeyError) as error:
            return dict(code=3, differences=[dict(path=f'facts/{version}', reason=str(error))])
        last = version
    if last != case['version']:
        differences.append(dict(path='cases/version', expected=last, actual=case['version']))
    actual_keys = {tuple(row) for row in store.db.execute(
        'SELECT kind,identity,version FROM identities WHERE case_id=?', (case_id,))}
    if actual_keys != expected_keys:
        differences.append(dict(path='identities', missing=sorted(expected_keys-actual_keys),
                                unexpected=sorted(actual_keys-expected_keys)))
    for table, keys in TABLES.items():
        actual, expected = store.rows(table, case_id), projection(state or {}, keys)
        for key in sorted(actual.keys() | expected.keys()):
            if actual.get(key) != expected.get(key):
                differences.append(dict(path='/'.join((table, *key)),
                                        expected=decode(expected[key]) if key in expected else None,
                                        actual=actual.get(key)))
    summary = {}
    if state and 'gutter_config' in state:
        summary['balance'] = storm.balance(state)
    if state and 'rail_config' in state:
        summary.update(loads=rail.loads(state), locks=rail.lock_loads(state), position=state['position'])
    if state and 'frames' in state:
        summary['membrane'] = membrane.current(state)
    return dict(code=3 if differences else 0, case_id=case_id, facts=last, differences=differences,
                recomputed=summary)
