"""Run the CRM agent from the terminal with an explicit human approval step.

Usage:
  python -m scripts.demo_run --lead L-1001 --decision approve
  python -m scripts.demo_run --lead L-1006 --interactive
  python -m scripts.demo_run --lead L-1010 --request "Qualify the lead and extract invoice_0000.pdf" --decision approve
"""
import argparse
import json
import sys

from pymongo import MongoClient

from crm_agent.agent import AgentService
from crm_agent.config import get_settings
from crm_agent.store import CRMStore
from crm_agent.tools import CRMTools


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lead", default="L-1001")
    parser.add_argument("--request", default=None)
    parser.add_argument("--decision", choices=["approve", "reject"], default="approve")
    parser.add_argument("--interactive", action="store_true", help="Ask y/n per pending approval")
    parser.add_argument("--json", action="store_true", help="Print the final state as JSON")
    args = parser.parse_args()

    settings = get_settings()
    client = MongoClient(settings.mongo_url, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    store = CRMStore(client[settings.mongo_db])
    if store.is_empty():
        store.reset(seed=True)
    tools = CRMTools(store, settings)
    service = AgentService(store, tools, settings=settings)

    started = service.start_run(args.lead, args.request)
    if not args.json:
        print(f"STATUS: {started['status']}  (planner: {(started.get('plan') or {}).get('planner_model')})")
        if started.get("error"):
            print("ERROR:", started["error"], "|", started.get("final_response"))
            client.close()
            return
        if started.get("injection", {}).get("flagged"):
            print("SECURITY: prompt injection signals ignored ->", started["injection"]["matches"])
        plan = started.get("plan") or {}
        print(f"QUALIFICATION: score={plan.get('score')} category={plan.get('category')} stage={plan.get('recommended_stage')}")
        print(f"WHY: {plan.get('rationale')}")
        print(f"SOURCES: {started.get('docs_source')} -> {[(d['title'], d['page']) for d in (started.get('documents') or [])]}")
        if started.get("invoice"):
            print("INVOICE:", {k: started["invoice"].get(k) for k in ("ok", "status", "needs_review", "flagged_fields", "code", "error")})
        for approval in started.get("approvals", []):
            print(f"\nPENDING APPROVAL {approval['id']} [{approval['tool_name']}] {approval['summary']}")
            if approval["tool_name"] == "update_lead":
                print("  changes:", approval["arguments"].get("changes"))
            else:
                print("  to:", approval["arguments"].get("recipient"), "| subject:", approval["arguments"].get("subject"))
                print("  body preview:", approval["arguments"].get("body", "")[:260].replace("\n", " "))

    if started["status"] != "awaiting_approval":
        if args.json:
            print(json.dumps({k: started.get(k) for k in ("status", "error", "final_response", "plan", "injection")}, indent=1, default=str))
        else:
            print("\nFINAL:\n" + (started.get("final_response") or ""))
        client.close()
        return

    decisions: dict[str, str] = {}
    if args.interactive:
        for approval in started["approvals"]:
            answer = input(f"Approve {approval['tool_name']} {approval['id']}? [y/N] ").strip().lower()
            decisions[approval["id"]] = "approve" if answer in ("y", "yes") else "reject"
    else:
        decisions = {a["id"]: args.decision for a in started["approvals"]}

    finished = service.resume_run(started["thread_id"], decisions, decided_by="cli-user")
    if args.json:
        print(json.dumps({k: finished.get(k) for k in ("status", "results", "lead_after", "final_response")}, indent=1, default=str))
    else:
        print("\nFINAL:\n" + (finished.get("final_response") or ""))
    client.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
