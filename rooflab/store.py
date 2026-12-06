"""SQLite transaction boundary, identity checks and materialized business entities."""
import json
import sqlite3
from fractions import Fraction

from . import coordination, rail as rail_module
from .input import schema
from .model import Error, dump, fields, ident, integer, require

VERSION = 1
TABLES = {
    'rail': ('rail_config', 'position', 'lock', 'rail_state', 'fixed_loads', 'fixed_wind', 'active', 'drive', 'wheel_frames', 'lock_frames'),
    'orders': ('orders',), 'segments': ('segments',),
    'membrane': ('membrane_config', 'temperatures', 'water', 'frame_version'), 'frames': ('frames',),
    'gutter': ('gutter_config', 'gutter', 'beat', 'initial_water'), 'weather': ('weather',), 'ledger': ('ledger',),
    'incidents': ('incidents', 'references'), 'observations': ('observations', 'evidence'),
}
COLLECTIONS = {'orders', 'segments', 'frames', 'weather', 'ledger', 'incidents', 'evidence', 'wheel_frames', 'lock_frames'}


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      default=lambda q: {'$fraction': str(q)})


def decode(text):
    return json.loads(text, object_hook=lambda obj: Fraction(obj['$fraction'])
                      if obj.keys() == {'$fraction'} and isinstance(obj['$fraction'], str) else obj)


def projection(state, keys):
    rows = {}
    for key in keys:
        if key in state:
            if key in COLLECTIONS:
                rows.update({(key, entity): encode(value) for entity, value in state[key].items()})
            else:
                rows[key, ''] = encode(state[key])
    return rows


class Store:
    def __init__(self, path, checkpoint=lambda _: None):
        self.path = path
        self.checkpoint = checkpoint
        self.db = self.connect()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def reopen(self):
        if str(self.path) != ':memory:':
            self.db.close()
            self.db = self.connect()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.db.close()

    def init(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            require(version in (0, VERSION), 'SCHEMA_VERSION', 2)
            if version == 0:
                require(not self.db.execute('SELECT name FROM sqlite_master').fetchone(), 'SCHEMA_VERSION', 2)
                self.db.execute('CREATE TABLE cases (id TEXT PRIMARY KEY, mode TEXT NOT NULL, version INTEGER NOT NULL)')
                self.db.execute('''CREATE TABLE facts (case_id TEXT REFERENCES cases(id), version INTEGER,
                                action TEXT NOT NULL, data TEXT NOT NULL, receipt TEXT NOT NULL,
                                PRIMARY KEY(case_id, version))''')
                self.db.execute('''CREATE TABLE identities (case_id TEXT, kind TEXT, identity TEXT, version INTEGER,
                                PRIMARY KEY(case_id, kind, identity),
                                FOREIGN KEY(case_id, version) REFERENCES facts(case_id, version))''')
                self.db.execute('CREATE TABLE receipts (id TEXT PRIMARY KEY, request TEXT NOT NULL, receipt TEXT NOT NULL)')
                for table in TABLES:
                    self.db.execute(f'''CREATE TABLE {table} (case_id TEXT REFERENCES cases(id),
                                    field TEXT, entity TEXT, value TEXT NOT NULL,
                                    PRIMARY KEY(case_id, field, entity))''')
                self.db.execute(f'PRAGMA user_version={VERSION}')
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def check(self):
        require(self.db.execute('PRAGMA user_version').fetchone()[0] == VERSION, 'SCHEMA_VERSION', 2)

    def case(self, case_id):
        return self.db.execute('SELECT * FROM cases WHERE id=?', (case_id,)).fetchone()

    def rows(self, table, case_id):
        return {(r['field'], r['entity']): r['value'] for r in self.db.execute(
            f'SELECT field, entity, value FROM {table} WHERE case_id=?', (case_id,))}

    def load(self, case):
        state = {'mode': case['mode']}
        for table, keys in TABLES.items():
            for key in keys:
                if key in COLLECTIONS:
                    state[key] = {}
            for (key, entity), value in self.rows(table, case['id']).items():
                if key in COLLECTIONS:
                    state[key][entity] = decode(value)
                else:
                    state[key] = decode(value)
        # Ordering is by commit sequence, independent of SQLite's textual key order.
        state['ledger'] = dict(sorted(state['ledger'].items(), key=lambda pair: int(pair[0])))
        state['open'] = {cause: history[-1] for cause, history in state['incidents'].items()
                         if history[-1]['closed'] is None}
        if 'frame_version' not in state:
            del state['frames']
        if 'gutter_config' not in state:
            for key in ('ledger', 'weather'):
                del state[key]
        if 'rail_config' not in state:
            for key in ('orders', 'segments', 'wheel_frames', 'lock_frames'):
                del state[key]
        return state

    def save(self, case_id, state, old):
        # Water data precedes the railway projection to expose the transaction boundary in tests.
        order = ('ledger', 'weather', 'gutter', 'membrane', 'frames', 'rail', 'orders', 'segments',
                 'incidents', 'observations')
        for table in order:
            new = projection(state, TABLES[table])
            before = projection(old or {}, TABLES[table])
            for (key, entity), value in new.items():
                if before.get((key, entity)) != value:
                    self.db.execute(f'''INSERT INTO {table} VALUES (?,?,?,?) ON CONFLICT(case_id,field,entity)
                                    DO UPDATE SET value=excluded.value''', (case_id, key, entity, value))
            if table == 'gutter':
                self.checkpoint('water_written')

    def command(self, action, request):
        envelope = fields(request, dict(case_id=ident, command_id=ident, expected_version=integer,
                                       data=lambda value: value))
        self.check()
        try:
            self.db.execute('BEGIN IMMEDIATE')
            result = self._command(action, envelope)
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def _command(self, action, envelope):
        from copy import deepcopy
        case_id, command_id = envelope['case_id'], envelope['command_id']
        case = self.case(case_id)
        supplied = envelope['data']
        domain = action.split('.')[0]
        if action == 'storm.setup':
            require(type(supplied) is dict and supplied.get('mode') in ('joint', 'storm'), 'CASE_MODE', 2)
            mode = supplied['mode']
            supplied = {key: value for key, value in supplied.items() if key != 'mode'}
        else:
            mode = case['mode'] if case else domain
        data = fields(supplied, schema(action, mode))
        if action == 'rail.schedule':
            # Feasibility queries settle nothing: no fact, no version, no receipt identity.
            require(mode == 'joint', 'CASE_UNKNOWN_OR_MODE', 2)
            state = self.load(case)
            return dict(case_id=case_id, decision='QUERIED', version=case['version'],
                        **rail_module.query_schedule(state, data))
        raw = dump(data)
        identity = dump(dict(action=action, mode=mode, case_id=case_id,
                             expected_version=envelope['expected_version'], data=data))
        previous = self.db.execute('SELECT * FROM receipts WHERE id=?', (command_id,)).fetchone()
        if previous:
            require(identity == previous['request'], 'COMMAND_CONFLICT', 4)
            return json.loads(previous['receipt'])
        keys = business_keys(action, data)
        for kind, key in keys:
            row = self.db.execute('''SELECT facts.* FROM identities JOIN facts USING(case_id,version)
                                   WHERE case_id=? AND kind=? AND identity=?''', (case_id, kind, key)).fetchone()
            if row:
                require(row['action'] == action and row['data'] == raw and case['mode'] == mode,
                        'FACT_CONFLICT', 4)
                receipt = json.loads(row['receipt'])
                self.record(command_id, identity, receipt)
                return receipt
        version = case['version'] if case else 0
        require(version == envelope['expected_version'], 'VERSION_CONFLICT', 4, current_version=version)
        before = self.load(case) if case else None
        receipt = dict(case_id=case_id, action=action, version_before=version, version_after=version,
                       evidence=data.get('evidence_id'), commit=None)
        try:
            state, details = coordination.apply(deepcopy(before), mode, action, data, version+1)
        except Error as error:
            if error.code != 3:
                raise
            receipt.update(code=3, decision='REJECTED', reasons=error.reasons, quantities=error.details)
        else:
            new = version+1
            receipt.update(code=0, decision='ACCEPTED', reasons=[], quantities=details, version_after=new, commit=new)
            if case is None:
                self.db.execute('INSERT INTO cases VALUES (?,?,?)', (case_id, mode, new))
            else:
                self.db.execute('UPDATE cases SET version=? WHERE id=?', (new, case_id))
            self.db.execute('INSERT INTO facts VALUES (?,?,?,?,?)', (case_id, new, action, raw, dump(receipt)))
            self.db.executemany('INSERT INTO identities VALUES (?,?,?,?)',
                                [(case_id, kind, key, new) for kind, key in keys])
            self.save(case_id, state, before)
        self.record(command_id, identity, receipt)
        return json.loads(dump(receipt))

    def record(self, command_id, identity, receipt):
        self.db.execute('INSERT INTO receipts VALUES (?,?,?)', (command_id, identity, dump(receipt)))


def business_keys(action, data):
    keys = []
    if 'evidence_id' in data:
        keys.append(('evidence', data['evidence_id']))
    if 'beat' in data:
        keys.append(('beat', str(data['beat'])))
    if 'segment' in data:
        keys.append(('segment', dump([data['order_id'], data['segment']])))
        # Schedule-bound segments carry an extra identity so a redelivery with
        # the named schedule/cut returns the original receipt instead of a
        # second fact; plain segments keep their historical key shape.
        if data.get('schedule') is not None:
            keys.append(('schedule_segment', dump(
                [data['order_id'], data['segment'], data['schedule'], data.get('cut_time')])))
    if 'observation' in data:
        keys.append((action, str(data['observation'])))
    return keys
