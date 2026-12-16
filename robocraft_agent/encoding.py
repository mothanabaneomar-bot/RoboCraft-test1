"""Versioned, deterministic JSON for application-owned records. No dynamic imports."""

from dataclasses import fields, is_dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from robocraft import contracts
from robocraft.forecast import BusinessCalendar
from robocraft.optimization import ApplicablePolicy
from robocraft.profit import CostPolicy
from robocraft.risk import Change, Demand, RiskScenario
from . import contracts as wire, gateway, openrouter, session


# openrouter contributes OpenRouterUsage (provider-reported cost and route), added 10 December 2026.
_TYPES = {cls.__name__: cls for module in (contracts, wire, gateway, session, openrouter)
          for cls in vars(module).values() if isinstance(cls, type)
          and cls.__module__ == module.__name__ and (is_dataclass(cls) or issubclass(cls, StrEnum))}
_TYPES.update({cls.__name__: cls for cls in (BusinessCalendar, ApplicablePolicy, CostPolicy, Change, Demand, RiskScenario)})


def encode(value):
    if isinstance(value, StrEnum):
        return [type(value).__name__, value.value]
    if value is None or type(value) in (bool, int, str, float):
        return value
    if is_dataclass(value):
        return [type(value).__name__, {f.name: encode(getattr(value, f.name)) for f in fields(value)}]
    if isinstance(value, dict):
        return ["map", sorted(([encode(k), encode(v)] for k, v in value.items()), key=lambda pair: json.dumps(pair[0]))]
    if isinstance(value, (tuple, list, frozenset)):
        values = list(map(encode, value))
        return [type(value).__name__, sorted(values, key=json.dumps) if isinstance(value, frozenset) else values]
    if isinstance(value, (date, datetime)):
        return [type(value).__name__, value.isoformat()]
    if isinstance(value, timedelta):
        return ["us", value // timedelta(microseconds=1)]
    if isinstance(value, ZoneInfo):
        return ["iana", value.key]
    if isinstance(value, tzinfo):
        return ["fixed", [encode(value.utcoffset(None)), value.tzname(None)]]
    if isinstance(value, (Decimal, Fraction)):
        return [type(value).__name__, str(value)]
    raise TypeError(type(value).__name__)


def decode(node):
    if not isinstance(node, list):
        return node
    tag, data = node
    if tag == "map":
        return {decode(k): decode(v) for k, v in data}
    if tag in ("tuple", "list", "frozenset"):
        return {"tuple": tuple, "list": list, "frozenset": frozenset}[tag](map(decode, data))
    if tag == "us":
        return timedelta(microseconds=data)
    if tag == "fixed":
        return timezone(decode(data[0]), data[1])
    scalar = {"iana": ZoneInfo, "date": date.fromisoformat, "datetime": datetime.fromisoformat,
              "Decimal": Decimal, "Fraction": Fraction}
    if tag in scalar:
        return scalar[tag](data)
    cls = _TYPES[tag]
    if issubclass(cls, StrEnum):
        return cls(data)
    return cls(**{k: decode(v) for k, v in data.items()})


def dump(value):
    return json.dumps(encode(value), ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def load(payload):
    return decode(json.loads(payload))


def digest(payload):
    return sha256(payload.encode("utf-8")).hexdigest()

