"""Version 1 planner wire contract. No role, evidence, consent or free-form output fields."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from hashlib import sha256
import re


class Tool(StrEnum):
    IMPORT = "import_file"
    READ = "read_snapshot"
    CLARIFY = "clarify"
    EVALUATE = "evaluate_basket"
    ASSESS = "assess_scenarios"
    RECONCILE = "reconcile_delivery"


PRESENT = "present_recommendation"
STOP = "stop"
# Batch 4E.1 (owner authorization, 11 December 2026): the planner's request to restate a goal that sets no pharmacy
# procurement objective. Not an issue in the data: it ends the task before any calculation, and the restated goal
# starts a new task.
OBJECTIVE_UNCLEAR = "OBJECTIVE_UNCLEAR"
OBJECTIVE_SCOPE = "OBJECTIVE_SCOPE"
OBJECTIVE_UNSUPPORTED = "OBJECTIVE_UNSUPPORTED"
SCOPE_QUESTION = "هل تريد توصية بطلبية شراء وفق أولوياتك المؤكدة، أم تقصد إجراءً آخر؟ وضّح المطلوب."
STEPS = frozenset((*Tool, PRESENT, STOP))
PROTECTED = frozenset(("approve", "review_order", "dispatch", "send_test_email"))
PLAN_STEPS = STEPS | PROTECTED | {
    "inspect_offers", "inspect_inventory", "resolve_conflict", "review_eligibility",
    "compare_alternatives", "establish_demand", "review_risk", "check_receipt",
}
REASONS = frozenset(("inspect", "resolve_gap", "compare", "verify", "recover", "report"))
PRIORITIES = frozenset(("SAFETY", "PROFIT", "AVAILABILITY"))
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")


class Rejection(ValueError):
    def __init__(self, code: str, field: str = ""):
        super().__init__(code)
        self.code = code
        self.field = field


def fields(value: object, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> dict:
    if type(value) is not dict:
        raise Rejection("INVALID_OBJECT")
    for key in required:
        if key not in value:
            raise Rejection("MISSING_FIELD", key)
    allowed = required + optional
    if len(value) > len(allowed) or any(key not in allowed for key in value):
        raise Rejection("UNEXPECTED_FIELD")
    return value


def identifier(value: object, field: str) -> str:
    if type(value) is not str or not ID.fullmatch(value):
        raise Rejection("INVALID_REFERENCE", field)
    return value


def valid_cutoff(value: object) -> bool:
    if type(value) is not str or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def choice(value: object, options, field: str) -> str:
    if type(value) is not str or len(value) > 64 or value not in options:
        raise Rejection("INVALID_CHOICE", field)
    return value


def audit_step(value: object) -> str:
    """Keep the ordered plan, while excluding arbitrary planner prose from audit and replay."""
    if type(value) is not str or not 1 <= len(value) <= 256 or not value.strip():
        raise Rejection("INVALID_PLAN_STEP", "plan")
    if value in PLAN_STEPS:
        return value
    return "private-step-" + sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def references(value: object, field: str, minimum: int = 0) -> tuple[str, ...]:
    if type(value) is not list or not minimum <= len(value) <= 512:
        raise Rejection("INVALID_LIST", field)
    result = tuple(identifier(item, field) for item in value)
    if len(set(result)) != len(result):
        raise Rejection("DUPLICATE_REFERENCE", field)
    return result


@dataclass(frozen=True)
class ImportFile:
    file_id: str
    mapping_version: str


@dataclass(frozen=True)
class ReadSnapshot:
    as_of: str
    sku_ids: tuple[str, ...]
    batch_id: str | None


@dataclass(frozen=True)
class Clarify:
    issue_id: str


@dataclass(frozen=True)
class PurchaseBasis:
    policy_version: str
    confirmed_priority_order: tuple[str, ...]
    basis: str
    horizon_days: int
    scenario_id: str | None = None


@dataclass(frozen=True)
class EvaluateBasket:
    snapshot_id: str
    terms: PurchaseBasis
    # Historical checkpoints stored this attribute. New planner proposals cannot supply it.
    method: str = "mip"


@dataclass(frozen=True)
class AssessScenarios:
    run_id: str
    scenario_ids: tuple[str, ...]


@dataclass(frozen=True)
class ReconcileDelivery:
    dispatch_id: str


@dataclass(frozen=True)
class Present:
    run_id: str


type Arguments = ImportFile | ReadSnapshot | Clarify | EvaluateBasket | AssessScenarios | ReconcileDelivery | Present | None


@dataclass(frozen=True)
class Action:
    name: str
    arguments: Arguments


@dataclass(frozen=True)
class Plan:
    steps: tuple[str, ...]
    reason: str | None


def proposal(value: object) -> tuple[Plan, dict]:
    msg = fields(value, ("version", "plan", "action"), ("reason",))
    if type(msg["version"]) is not int or msg["version"] != 1:
        raise Rejection("UNSUPPORTED_VERSION", "version")
    steps = msg["plan"]
    if type(steps) is not list or not 1 <= len(steps) <= 24:
        raise Rejection("INVALID_PLAN", "plan")
    plan = Plan(tuple(audit_step(s) for s in steps),
                choice(msg["reason"], REASONS, "reason") if "reason" in msg else None)
    return plan, msg["action"]


def parse_action(value: object) -> Action:
    msg = fields(value, ("name", "args"))
    name = msg["name"]
    if type(name) is not str or len(name) > 64:
        raise Rejection("INVALID_TOOL_NAME")
    if name in PROTECTED:
        raise Rejection("PROTECTED_SERVICE")
    if name not in STEPS:
        raise Rejection("UNKNOWN_ACTION")
    a = msg["args"]
    match name:
        case Tool.IMPORT:
            fields(a, ("file_id", "mapping_version"))
            args = ImportFile(identifier(a["file_id"], "file_id"), identifier(a["mapping_version"], "mapping_version"))
        case Tool.READ:
            fields(a, ("as_of", "sku_ids"), ("batch_id",))
            stamp = a["as_of"]
            if not valid_cutoff(stamp):
                raise Rejection("INVALID_UTC", "as_of")
            args = ReadSnapshot(stamp, tuple(sorted(references(a["sku_ids"], "sku_ids"))),
                                identifier(a["batch_id"], "batch_id") if "batch_id" in a else None)
        case Tool.CLARIFY:
            fields(a, ("issue_id",))
            args = Clarify(identifier(a["issue_id"], "issue_id"))
        case Tool.EVALUATE:
            fields(a, ("snapshot_id", "policy_version", "confirmed_priority_order", "basis", "horizon_days"), ("scenario_id",))
            order = references(a["confirmed_priority_order"], "confirmed_priority_order", 3)
            if set(order) != PRIORITIES:
                raise Rejection("INVALID_PRIORITIES", "confirmed_priority_order")
            days = a["horizon_days"]
            if type(days) is not int or days < 1:
                raise Rejection("INVALID_HORIZON", "horizon_days")
            basis = choice(a["basis"], ("forecast", "target", "scenario"), "basis")
            if ("scenario_id" in a) != (basis == "scenario"):
                raise Rejection("INVALID_SCENARIO_BASIS", "scenario_id")
            terms = PurchaseBasis(identifier(a["policy_version"], "policy_version"), order, basis, days,
                                  identifier(a["scenario_id"], "scenario_id") if "scenario_id" in a else None)
            args = EvaluateBasket(identifier(a["snapshot_id"], "snapshot_id"), terms)
        case Tool.ASSESS:
            fields(a, ("run_id", "scenario_ids"))
            args = AssessScenarios(identifier(a["run_id"], "run_id"), tuple(sorted(references(a["scenario_ids"], "scenario_ids", 1))))
        case Tool.RECONCILE:
            fields(a, ("dispatch_id",))
            args = ReconcileDelivery(identifier(a["dispatch_id"], "dispatch_id"))
        case "present_recommendation":
            fields(a, ("run_id",))
            args = Present(identifier(a["run_id"], "run_id"))
        case "stop":
            fields(a, ())
            args = None
    return Action(name, args)
