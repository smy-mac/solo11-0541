"""Exact input types and business errors."""
import json
import re
from fractions import Fraction

SIDES = ('L', 'R')
ZONES = ('1', '2')


class Error(Exception):
    def __init__(self, code, *reasons, **details):
        self.code, self.reasons, self.details = code, reasons, details
        super().__init__(*reasons)


def require(condition, reason, code=3, **details):
    if not condition:
        raise Error(code, reason, **details)


def pairs(items):
    result = {}
    for key, value in items:
        require(key not in result, 'DUPLICATE_KEY', 2)
        result[key] = value
    return result


def invalid(_):
    raise Error(2, 'INVALID_NUMBER')


def read(text):
    return json.loads(text, object_pairs_hook=pairs, parse_float=invalid, parse_constant=invalid)


def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      default=lambda q: f'{q.numerator}/{q.denominator}')


def obj(value, fields):
    require(type(value) is dict and value.keys() == set(fields), 'INVALID_FIELDS', 2,
            expected=list(fields))
    return value


def ident(value):
    require(type(value) is str and bool(value.strip()), 'INVALID_ID', 2)
    return value


def integer(value):
    require(type(value) is int and value >= 0, 'INVALID_SEQUENCE', 2)
    return value


def boolean(value):
    require(type(value) is bool, 'INVALID_BOOLEAN', 2)
    return value


def number(value, *, signed=False, positive=False, ratio=False, unknown=False, stored=False):
    if value is None and unknown:
        return None
    pattern = r'-?[0-9]+/[1-9][0-9]*' if stored else r'-?[0-9]+(?:\.[0-9]{1,6})?'
    require(type(value) is int or (type(value) is str and re.fullmatch(pattern, value)),
            'INVALID_QUANTITY', 2)
    try:
        q = Fraction(value)
    except ValueError as exc:
        raise Error(2, 'INVALID_QUANTITY') from exc
    require(abs(q) <= 10**6 and (signed or q >= 0) and (not positive or q > 0)
            and (not ratio or q <= 1), 'QUANTITY_RANGE', 2)
    return q


class _Optional:
    """Marker for a field that may be omitted from an otherwise strict object."""

    def __init__(self, convert):
        self.convert = convert


def optional(convert):
    return _Optional(convert)


def fields(value, schema):
    require(type(value) is dict and value.keys() <= set(schema), 'INVALID_FIELDS', 2,
            expected=list(key for key in schema if not isinstance(schema[key], _Optional)))
    result = {}
    for key, convert in schema.items():
        if isinstance(convert, _Optional):
            if key in value:
                result[key] = convert.convert(value[key])
        else:
            result[key] = convert(value[key])
    return result


def mapping(keys, convert):
    return lambda value: {k: convert(v) for k, v in obj(value, keys).items()}
