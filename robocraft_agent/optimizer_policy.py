"""Purchase search policy over the pinned engine. Both paths spend the same search object."""
from time import monotonic

from robocraft.optimization import _greedy, _Search


SEARCH_SECONDS = 20.0
MAX_CANDIDATES = 10000
# The reviewed engine exposes this specific component admission failure as TimeoutError.
# Any other limit, changed diagnostic, uncertainty or incumbent keeps the MILP result.
COMPONENT_LIMIT = "Component pattern domain exceeds the configured limit"


def purchase_search(report, *, draw_at, scenario_id, cost_policy, applicable_policy, largest_remainder_terms):
    search = _Search(report, draw_at, scenario_id, cost_policy, applicable_policy,
                     largest_remainder_terms, MAX_CANDIDATES, SEARCH_SECONDS)
    try:
        from robocraft.milp import solve
    except ModuleNotFoundError as exc:
        if exc.name not in {"scipy", "numpy"}:
            raise
        search.uncertain = True
        search.notes.add(f"Missing pinned optimization dependency: {exc.name}")
        return search.finish("milp", False), None
    try:
        return solve(search), None
    except TimeoutError as exc:
        search.notes.add(str(exc))
        first = search.finish("milp", False, limited=True)
        if (exc.args != (COMPONENT_LIMIT,) or first.status != "LIMIT" or first.ranked or
                search.uncertain or search.rank_times or search.evaluated >= search.max_candidates
                or monotonic() >= search.deadline):
            return first, None

    fallback = dict(reason="COMPONENT_PATTERN_LIMIT", primary_status=first.status,
                    primary_evaluated=first.evaluated, primary_seconds=first.elapsed,
                    candidate_limit=search.max_candidates, seconds_limit=SEARCH_SECONDS)
    try:
        # _greedy checks this original deadline and candidate counter before each score.
        _greedy(search)
    except TimeoutError as exc:
        search.notes.add(str(exc))
    result = search.finish("greedy", False, limited=True)
    fallback.update(total_evaluated=search.evaluated, total_seconds=result.elapsed)
    # A financial operation already admitted by the cooperative deadline can return late.
    # Do not publish an over-budget or uncertain fallback.
    if search.uncertain or monotonic() > search.deadline or search.evaluated > search.max_candidates:
        fallback["accepted"] = False
        return first, fallback
    fallback["accepted"] = True
    return result, fallback
