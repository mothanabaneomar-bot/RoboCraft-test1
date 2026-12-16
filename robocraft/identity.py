"""Stable identities for forecast context and financial comparisons."""
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
from zoneinfo import ZoneInfo


def zone_key(zone):
    if isinstance(zone, ZoneInfo):
        return zone.key
    if isinstance(zone, timezone):
        offset = zone.utcoffset(None)
        return f"fixed:{offset // timedelta(microseconds=1)}:{zone.tzname(None)}"
    raise ValueError("Require an identified IANA business timezone or a fixed offset")


def _encoded(value):
    if value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("Aware timestamp required")
        return ["instant", value.astimezone(timezone.utc).isoformat()]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    if isinstance(value, tzinfo):
        return ["zone", zone_key(value)]
    if isinstance(value, timedelta):
        return ["microseconds", value // timedelta(microseconds=1)]
    if isinstance(value, (Decimal, Fraction)):
        return ["rational", *value.as_integer_ratio()]
    if is_dataclass(value):
        return [type(value).__name__, {f.name: _encoded(getattr(value, f.name)) for f in fields(value)}]
    if isinstance(value, Mapping):
        return ["mapping", sorted(([_encoded(k), _encoded(v)] for k, v in value.items()), key=_json)]
    if isinstance(value, (set, frozenset)):
        return ["set", sorted(map(_encoded, value), key=_json)]
    if isinstance(value, (tuple, list)):
        return [_encoded(v) for v in value]
    raise ValueError(f"Unsupported identity field {type(value).__name__}")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def fingerprint(value):
    return sha256(_json(_encoded(value)).encode("utf8")).hexdigest()
