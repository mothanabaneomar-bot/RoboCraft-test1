"""Controlled planner transport for offline integration tests and labelled demonstrations. Not a model.

It replaces only the HTTPS transport under the real GeminiPlanner adapter: the agent, Guard C, the application
and the financial engines run unchanged. It decides from the planner context alone (the same JSON body the
adapter would send to Gemini), so every choice remains a proposal checked by Guard C.

It reports no token usage and no model version, so nothing is shown as provider metadata. Optional injected
failures raise the same transient ProviderFailure the real transport raises for an HTTP 503 response.
The planner's identifier is set to CONTROLLED_ID so recorded events never name Gemini for these runs.
"""
import json

from robocraft_agent import gemini
from robocraft_agent.session import ProviderFailure, ProviderIssue

CONTROLLED_ID = "controlled-test-wire"


def _reply(name, args=None, plan=None):
    return {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [
        {"functionCall": {"name": name, "args": {"plan": plan or [name], **(args or {})}}}]}}]}


class ControlledWire:
    """Deterministic choices from the visible context. failures: 1-based request numbers answered with http_503."""

    def __init__(self, failures=()):
        self.failures = frozenset(failures)
        self.requests = 0

    def request(self, model, body):
        self.requests += 1
        if self.requests in self.failures:
            raise ProviderFailure(ProviderIssue.OUTAGE, transient=True, detail="http_503")
        c = json.loads(body["contents"][0]["parts"][0]["text"])
        history = c["observations"]
        last = history[-1]["outcome"]["code"] if history else None
        if c["mode"] == "query":
            if c["dispatch_ids"] and len(history) < 2:
                return _reply("reconcile_delivery", {"dispatch_id": c["dispatch_ids"][0]})
            return _reply("stop")
        issues, answered = set(c["issues"]), set(c["answered_issues"])
        if last == "INCONSISTENT_QUOTED_PRICE":
            return _reply("clarify", {"issue_id": "SHEET_REFRESH_REQUIRED"})
        imported = (c.get("snapshot_readiness") or {}).get("imported_source")
        tried = [o["outcome"]["code"] for o in history if o["action"] == "import_file"]
        failed = bool(tried) and tried[-1] != "SHEET_SNAPSHOT_READ"
        if c["files"] and not failed and ("SHEET_REFRESH_REQUIRED" in issues or not imported):
            return _reply("import_file", c["files"][0], ["import_file", "evaluate_basket"])
        if "FINANCIAL_INPUTS_INCOMPLETE" in issues - answered:
            return _reply("clarify", {"issue_id": "FINANCIAL_INPUTS_INCOMPLETE"}, ["clarify", "evaluate_basket"])
        if not history:
            return _reply("read_snapshot", {"as_of": c["snapshot_as_of"], "sku_ids": []},
                          ["read_snapshot", "evaluate_basket", "assess_scenarios", "present_recommendation"])
        if not c["run_id"]:
            return _reply("evaluate_basket", {**c["terms"], "snapshot_id": c["snapshot_id"]},
                          ["evaluate_basket", "assess_scenarios", "present_recommendation"])
        if last == "FIXED_BASKET_ASSESSED":
            return _reply("present_recommendation", {"run_id": c["run_id"]})
        return _reply("assess_scenarios", {"run_id": c["run_id"], "scenario_ids": c["scenario_ids"] or []},
                      ["assess_scenarios", "present_recommendation"])


def controlled_planner(goal, failures=()):
    """The real GeminiPlanner over the controlled transport, labelled with CONTROLLED_ID."""
    planner = gemini.GeminiPlanner(gemini.CANDIDATES[1], ControlledWire(failures), synthetic_goal=goal)
    planner.model_id = CONTROLLED_ID  # recorded events must not name Gemini for a controlled run
    return planner
