"""Offline JSON command interface."""
import argparse
from pathlib import Path
import json
import sqlite3
import sys

from . import audit, demo, membrane, rail, storm
from .input import slot_specs
from .model import Error, dump, read, require
from .store import Store

DOMAINS = {
    'rail': ('start', 'step', 'interrupt', 'locate', 'align', 'resume', 'lock', 'unlock',
             'clear', 'reroute', 'plan', 'schedule'),
    'membrane': ('temperature', 'observe-water', 'clear'),
    'storm': ('tick', 'service', 'clear'),
}
VIEWS = {'rail': 'loads', 'membrane': 'inspect', 'storm': 'balance'}


def parser():
    root = argparse.ArgumentParser(description='穹轨雨衡 · 离线屋盖演练台')
    root.add_argument('--db', required=True, help='SQLite 文件')
    commands = root.add_subparsers(dest='domain', required=True)
    for name in ('init', 'demo'):
        commands.add_parser(name)
    commands.add_parser('audit').add_argument('case')
    for domain, actions in DOMAINS.items():
        branches = commands.add_parser(domain).add_subparsers(dest='verb', required=True)
        for name in ('setup', *actions):
            branches.add_parser(name).add_argument('file', type=Path)
        for name in ('query', VIEWS[domain]):
            branches.add_parser(name).add_argument('case')
    return root


def query(store, args):
    store.check()
    store.db.execute('BEGIN')
    try:
        case = store.case(args.case)
        require(case and case['mode'] in ('joint', args.domain), 'CASE_UNKNOWN_OR_MODE')
        state = store.load(case)
        result = dict(case_id=args.case, mode=case['mode'], version=case['version'],
                      open=state['open'], incidents=state['incidents'], references=state['references'],
                      evidence=state['evidence'])
        if args.verb == 'query':
            result['facts'] = [dict(version=row['version'], action=row['action'],
                                    data=json.loads(row['data'])) for row in store.db.execute(
                'SELECT version,action,data FROM facts WHERE case_id=? ORDER BY version', (args.case,))]
        if args.domain == 'rail':
            result.update(loads=state['wheel_frames'][str(state['references']['WHEEL_LOAD'])],
                          locks=state['lock_frames'][str(state['references']['LOCK_LOAD'])]['locks'],
                          gates=rail.gates(state), wind=rail.wind(state))
            for key in ('position', 'lock', 'rail_state', 'orders', 'segments', 'active', 'rail_config', 'wheel_frames', 'lock_frames'):
                result[key] = state[key]
            result['load_reference'] = state['references']['WHEEL_LOAD']
            result['skew'] = None if state['position'] is None else abs(state['position']['L']-state['position']['R'])
            result['slot_budgets'] = {
                order_id: dict(target=item['target'], deadline=item['arrangement']['deadline'],
                              slot_used=item.get('slot_used', 0))
                for order_id, item in state['orders'].items() if item.get('arrangement')}
            active_item = state['orders'].get(state['active']) if state.get('active') else None
            if active_item is not None and active_item.get('arrangement'):
                arrangement = active_item['arrangement']
                used = active_item.get('slot_used', 0)
                tail = arrangement['slots'][used:arrangement['deadline']]
                completion = rail.find_completion(state, active_item['target'], tail,
                                                 start_position=state['position'])
                result['slot_margin'] = dict(
                    order_id=state['active'], slot_used=used, deadline=arrangement['deadline'],
                    remaining_seconds=arrangement['deadline']-used,
                    completion_available=completion is not None,
                    earliest_remaining=None if completion is None else completion['earliest'],
                    arrangement=None if completion is None else completion['arrangement'])
        if args.domain == 'membrane':
            result.update(current=membrane.current(state), frames=state['frames'],
                          frame_version=state['frame_version'], membrane_config=state['membrane_config'],
                          latest_tick=storm.latest_tick(state))
        if args.domain == 'storm':
            result.update(gutter=state['gutter'], gutter_state='HOLDING' if state['gutter'] else 'DRY',
                          beat=state['beat'], weather=state['weather'], ledger=state['ledger'],
                          balance=storm.balance(state), gutter_config=state['gutter_config'],
                          latest_tick=storm.latest_tick(state))
        return result
    finally:
        store.db.rollback()


def plan_query(store, args):
    """Read-only 在途查期.

    Accepts either the query document ``{case_id, slots:[...]}`` or a full
    command envelope whose ``data`` carries ``slots`` (the query is never
    committed and never advances the case version).
    """
    store.check()
    payload = read(args.file.read_text(encoding='utf-8'))
    if isinstance(payload, dict) and isinstance(payload.get('data'), dict) and 'slots' in payload['data']:
        case_id = payload.get('case_id')
        slots_payload = payload['data']['slots']
    else:
        case_id = payload.get('case_id') if isinstance(payload, dict) else None
        slots_payload = payload.get('slots') if isinstance(payload, dict) else None
    case = store.case(case_id)
    require(case is not None, 'CASE_UNKNOWN')
    slots = slot_specs(slots_payload)
    store.db.execute('BEGIN')
    try:
        state = store.load(case)
        inquiry = rail.inquire(state, slots)
        return dict(code=0, decision='INQUIRY', case_id=case_id,
                    mode=case['mode'], version=case['version'], **inquiry)
    finally:
        store.db.rollback()


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        with Store(args.db) as store:
            if args.domain == 'init':
                store.init()
                result = dict(decision='INITIALIZED', schema_version=1)
            elif args.domain == 'demo':
                store.check()
                result = demo.demo(store)
            elif args.domain == 'audit':
                result = audit.audit(store, args.case)
            elif args.domain == 'rail' and args.verb in ('plan', 'schedule'):
                result = plan_query(store, args)
            elif hasattr(args, 'case'):
                result = query(store, args)
            else:
                result = store.command(f'{args.domain}.{args.verb}', read(args.file.read_text(encoding='utf-8')))
    except Error as error:
        result = dict(code=error.code, decision='ERROR', reasons=error.reasons, **error.details)
    except (OSError, ValueError) as error:
        result = dict(code=2, decision='ERROR', reasons=['INPUT'], detail=str(error))
    except (sqlite3.Error, RuntimeError) as error:
        result = dict(code=5, decision='ERROR', reasons=['STORAGE_OR_INTERRUPTION'], detail=str(error))
    print(dump(result))
    return result.get('code', 0)


if __name__ == '__main__':
    sys.exit(main())
