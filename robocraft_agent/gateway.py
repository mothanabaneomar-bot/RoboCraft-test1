"""Guard C. All authority comes from the calling application, outside planner messages."""

from dataclasses import dataclass
from enum import StrEnum

from .contracts import (
    ID, OBJECTIVE_SCOPE, OBJECTIVE_UNSUPPORTED, OBJECTIVE_UNCLEAR, PRESENT, PRIORITIES, Action, AssessScenarios, Clarify, EvaluateBasket, ImportFile, Present,
    PurchaseBasis, ReadSnapshot, ReconcileDelivery, Rejection, Tool, valid_cutoff,
)


class Mode(StrEnum):
    PURCHASE = "purchase"
    QUERY = "query"


@dataclass(frozen=True)
class Scope:
    pharmacy_id: str
    task_id: str
    mode: Mode


@dataclass(frozen=True)
class BasketRecord:
    """Host-issued evidence for one immutable recommended basket in one run."""

    scope: Scope
    run_id: str
    snapshot_id: str
    revision: int
    basket_id: str
    terms: PurchaseBasis
    eligible: bool = False
    demand_basis_checked: bool = False
    optimized: bool = False
    profit_evaluated: bool = False
    hard_constraints_passed: bool = False
    verification_ref: str | None = None
    # Only successfully verified Fixed Basket assessments of this exact version.
    assessed_scenarios: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Facts:
    """One atomically read, scoped application view. A material change advances revision.

    Supply only app-issued opaque handles. Source text and external payloads are
    deliberately absent. None from the host reader means validation is unavailable.
    """

    scope: Scope
    revision: int
    permissions: frozenset[Tool]
    complete: bool
    consistent: bool
    fresh: bool
    saved_results_valid: bool
    snapshot_id: str | None = None
    terms: PurchaseBasis | None = None
    files: frozenset[ImportFile] = frozenset()
    sku_ids: frozenset[str] = frozenset()
    batch_ids: frozenset[str] = frozenset()
    issues: frozenset[str] = frozenset()
    answered: frozenset[str] = frozenset()
    dispatch_ids: frozenset[str] = frozenset()
    # None = source not checked. Empty = checked and no valid scenario basis.
    scenarios: frozenset[str] | None = None
    basket: BasketRecord | None = None
    warnings: frozenset[str] = frozenset()
    demand_scenarios: frozenset[str] | None = None
    snapshot_as_of: str | None = None
    # Host-confirmed source for this snapshot, if known. Informational only.
    snapshot_source: ImportFile | None = None

    def input_blockers(self) -> tuple[str, ...]:
        return tuple(code for ready, code in (
            (self.complete, "FINANCIAL_INPUTS_INCOMPLETE"),
            (self.consistent, "FINANCIAL_INPUTS_INCONSISTENT"),
            (self.fresh, "FINANCIAL_INPUTS_STALE"),
        ) if not ready)

    def validated(self, scope: Scope) -> bool:
        """Validate the authority and shape of the view, including negative readiness reports."""
        if self.snapshot_as_of is not None and not valid_cutoff(self.snapshot_as_of):
            return False
        if (self.scope != scope or type(self.revision) is not int or self.revision < 0
                or type(self.scope.mode) is not Mode
                or not all(type(flag) is bool for flag in (self.complete, self.consistent, self.fresh, self.saved_results_valid))):
            return False
        if type(self.permissions) is not frozenset or any(type(p) is not Tool for p in self.permissions):
            return False
        if type(self.warnings) is not frozenset or self.warnings - {"LIMITED_EVIDENCE", "FORECAST_UNAVAILABLE", "ORDERING_UNPROVEN", "SCENARIO_CONSTRAINT_BREACH"}:
            return False
        catalogs = (self.sku_ids, self.batch_ids, self.issues, self.answered, self.dispatch_ids)
        if self.scenarios is not None:
            catalogs += (self.scenarios,)
        if self.demand_scenarios is not None:
            catalogs += (self.demand_scenarios,)
        if type(self.files) is not frozenset or len(self.files) > 512:
            return False
        refs = [self.snapshot_id] if self.snapshot_id is not None else []
        for file in self.files:
            if type(file) is not ImportFile:
                return False
            refs.extend((file.file_id, file.mapping_version))
        if self.basket is not None:
            record = self.basket
            if (type(record) is not BasketRecord or type(record.scope) is not Scope
                    or type(record.scope.mode) is not Mode or type(record.revision) is not int or record.revision < 0
                    or type(record.terms) is not PurchaseBasis or type(record.terms.horizon_days) is not int
                    or not all(type(v) is bool for v in (record.eligible, record.demand_basis_checked,
                               record.optimized, record.profit_evaluated, record.hard_constraints_passed))):
                return False
            refs.extend((record.run_id, record.snapshot_id, record.basket_id))
            if record.verification_ref is not None:
                refs.append(record.verification_ref)
            catalogs += (record.assessed_scenarios,)
        for t in (self.terms, self.basket.terms if self.basket else None):
            if t is None:
                continue
            if (type(t) is not PurchaseBasis or type(t.confirmed_priority_order) is not tuple
                    or len(t.confirmed_priority_order) != 3 or set(t.confirmed_priority_order) != PRIORITIES
                    or t.basis not in ("target", "forecast", "scenario") or (t.basis == "scenario") != (t.scenario_id is not None)
                    or type(t.horizon_days) is not int or t.horizon_days <= 0):
                return False
            refs.append(t.policy_version)
            if t.scenario_id is not None:
                refs.append(t.scenario_id)
        for catalog in catalogs:
            if type(catalog) is not frozenset or len(catalog) > 512:
                return False
            refs.extend(catalog)
        return all(type(ref) is str and ID.fullmatch(ref) for ref in refs)

    def readiness_warnings(self) -> tuple[str, ...]:
        return self.input_blockers() + (() if self.saved_results_valid else ("SAVED_RESULT_INVALID",))


@dataclass(frozen=True)
class Outcome:
    request_id: str
    code: str
    field: str = ""
    retryable: bool = False
    evidence_refs: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def current_basket(facts: Facts, run_id: str) -> BasketRecord:
    record = facts.basket
    if record is None or record.run_id != run_id:
        raise Rejection("UNKNOWN_RESULT", "run_id")
    if record.scope != facts.scope:
        raise Rejection("RESULT_SCOPE_DENIED", "run_id")
    if not facts.saved_results_valid:
        raise Rejection("SAVED_RESULT_INVALID", "run_id")
    if blockers := facts.input_blockers():
        raise Rejection(blockers[0])
    if (record.revision != facts.revision or not facts.snapshot_id or record.snapshot_id != facts.snapshot_id
            or facts.terms is None or record.terms != facts.terms):
        raise Rejection("STALE_RESULT", "run_id")
    return record


def check(action: Action, facts: Facts) -> None:
    """Validate the selected action. Never choose a replacement or call a tool here."""
    name, args = action.name, action.arguments
    if name in Tool and Tool(name) not in facts.permissions:
        raise Rejection("TOOL_DENIED")
    if facts.scope.mode == Mode.QUERY and name in (Tool.IMPORT, Tool.EVALUATE, Tool.ASSESS):
        raise Rejection("READ_ONLY_TASK")
    match args:
        case ImportFile():
            if args not in facts.files:
                raise Rejection("SOURCE_DENIED", "file_id")
        case ReadSnapshot():
            if args.batch_id is not None and args.batch_id not in facts.batch_ids:
                raise Rejection("SOURCE_DENIED", "batch_id")
            if not facts.sku_ids.issuperset(args.sku_ids):
                raise Rejection("SOURCE_DENIED", "sku_ids")
        case Clarify():
            if args.issue_id == OBJECTIVE_UNCLEAR:
                return  # asks the human to restate the goal; nothing in the data to resolve
            if args.issue_id in (OBJECTIVE_SCOPE, OBJECTIVE_UNSUPPORTED):
                if facts.scope.mode != Mode.PURCHASE:
                    raise Rejection("READ_ONLY_TASK")
                return
            if args.issue_id not in facts.issues:
                raise Rejection("UNKNOWN_ISSUE", "issue_id")
            if args.issue_id == "FINANCIAL_INPUTS_STALE" and Tool.IMPORT in facts.permissions and facts.files:
                # Stale inputs are resolved by an authorized refresh, which the planner may request itself; the
                # pharmacist cannot resolve them from the interface (Q09, owner authorization 11 December 2026).
                raise Rejection("SOURCE_REFRESH_AVAILABLE", "issue_id")
        case EvaluateBasket():
            if blockers := facts.input_blockers():
                raise Rejection(blockers[0])
            if args.snapshot_id != facts.snapshot_id:
                raise Rejection("STALE_SNAPSHOT", "snapshot_id")
            if facts.terms is None or args.terms != facts.terms:
                raise Rejection("CONFIRMED_BASIS_REQUIRED")
            demand = facts.scenarios if facts.demand_scenarios is None else facts.demand_scenarios
            if args.terms.scenario_id and args.terms.scenario_id not in (demand or ()):
                raise Rejection("UNKNOWN_SCENARIO", "scenario_id")
        case AssessScenarios():
            current_basket(facts, args.run_id)
            if not facts.scenarios or not facts.scenarios.issuperset(args.scenario_ids):
                raise Rejection("UNKNOWN_SCENARIO", "scenario_ids")
        case ReconcileDelivery():
            if args.dispatch_id not in facts.dispatch_ids:
                raise Rejection("UNKNOWN_DISPATCH", "dispatch_id")
        case Present():
            if Tool.EVALUATE not in facts.permissions:
                raise Rejection("RESULT_ACCESS_DENIED")
            record = current_basket(facts, args.run_id)
            gates = (
                (record.eligible, "READINESS_REQUIRED"),
                (record.demand_basis_checked, "DEMAND_BASIS_REQUIRED"),
                (record.optimized, "OPTIMIZATION_REQUIRED"),
                (record.profit_evaluated, "FINANCIAL_EVALUATION_REQUIRED"),
                (record.hard_constraints_passed, "HARD_CONSTRAINT_BLOCK"),
                (bool(record.verification_ref), "INDEPENDENT_VERIFICATION_REQUIRED"),
                (facts.scenarios is not None, "SCENARIO_BASIS_UNKNOWN"),
            )
            for passed, code in gates:
                if passed is not True:
                    raise Rejection(code)
            if not record.assessed_scenarios.issuperset(facts.scenarios):
                raise Rejection("FIXED_BASKET_REQUIRED", "scenario_ids")
        case None:  # stop
            if ready_to_present(facts):
                # A stop now would abandon a verified result the human has not seen (D1, Batch 4E.1). Stopping stays
                # allowed whenever the objective cannot be met; presenting approves and sends nothing.
                raise Rejection("OBJECTIVE_UNFINISHED", "run_id")


def ready_to_present(facts: Facts) -> bool:
    """The task's verified result passes every presentation gate now, as in the observed D1 stop after a completed
    Fixed Basket assessment, in a purchase task. Never presents anything."""
    if facts.scope.mode != Mode.PURCHASE or facts.basket is None or Tool.EVALUATE not in facts.permissions:
        return False
    try:
        check(Action(PRESENT, Present(facts.basket.run_id)), facts)
    except Rejection:
        return False
    return True


class ReadStatus(StrEnum):
    """Batch 1 supports read failure handling. Live data ports are disconnected."""

    UNAVAILABLE = "ADAPTER_UNAVAILABLE"
    TRANSIENT = "TRANSIENT_READ"


async def disconnected_read(scope: Scope, args: ReadSnapshot | ReconcileDelivery) -> ReadStatus:
    return ReadStatus.UNAVAILABLE
