"""LangGraph CRM agent: research → qualify → propose → human approval → execute → summarise.

The graph never writes to leads or follow-ups directly. It can only create *pending approvals*
through the tool layer. A human resumes the graph with approve/reject decisions (or decides via
the approvals API), and only then does the store execute the change and log it.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from crm_agent.config import Settings, get_settings
from crm_agent.planner import build_planner
from crm_agent.security import scan_untrusted
from crm_agent.store import CRMStore
from crm_agent.tools import CRMTools

DEFAULT_REQUEST = "Qualify this lead, look up relevant product or policy documents, and draft a follow-up email."
_INVOICE_PATH_RE = re.compile(r"[\w./-]+\.(?:pdf|png|jpe?g|tiff?|webp)", re.I)


class AgentState(TypedDict, total=False):
    run_id: str
    lead_id: str
    request: str
    lead: dict[str, Any] | None
    pre_snapshot: dict[str, Any] | None
    injection: dict[str, Any]
    documents: list[dict[str, Any]]
    docs_source: str
    invoice: dict[str, Any] | None
    plan: dict[str, Any] | None
    proposed: list[dict[str, Any]]
    blocked: list[dict[str, Any]]
    decisions: dict[str, str]
    decided_by: str
    decision_note: str | None
    results: list[dict[str, Any]]
    lead_after: dict[str, Any] | None
    status: str
    error: str | None
    final_response: str | None
    tool_calls: list[str]


def public_approval(approval: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": approval["id"], "tool_name": approval["tool_name"], "summary": approval["summary"],
        "arguments": approval["arguments"], "status": approval["status"], "lead_id": approval.get("lead_id"),
        "run_id": approval.get("run_id"),
    }


def build_graph(store: CRMStore, tools: CRMTools, planner: Any, checkpointer: Any | None = None):
    def _inj(scan_matches: list[str], hidden: int = 0, sources: list[str] | None = None) -> dict[str, Any]:
        return {"flagged": bool(scan_matches or hidden), "matches": list(dict.fromkeys(scan_matches)), "hidden_characters": hidden, "sources": sources or []}

    # ------------------------------------------------------------------ nodes
    def intake(state: AgentState) -> dict[str, Any]:
        run_id, lead_id = state["run_id"], state["lead_id"]
        result = tools.call("get_lead", {"lead_id": lead_id}, run_id=run_id, actor="agent", lead_id=lead_id)
        if not result.get("ok"):
            return {"error": result.get("error", "lead not found"), "status": "failed", "final_response": f"I could not load lead '{lead_id}': {result.get('error')}", "tool_calls": ["get_lead"]}
        lead = result["lead"]

        matches: list[str] = []
        sources: list[str] = []
        hidden = 0
        req_scan = scan_untrusted(state.get("request") or DEFAULT_REQUEST, max_chars=2000)
        if req_scan.flagged:
            matches += [f"request:{m}" for m in req_scan.matches]
            sources.append("request")
            hidden += req_scan.hidden_characters
        need_scan = scan_untrusted(lead.get("need"), max_chars=1000)
        if need_scan.flagged:
            matches += [f"need:{m}" for m in need_scan.matches]
            sources.append("need")
            hidden += need_scan.hidden_characters
        clean_notes = []
        for index, note in enumerate(lead.get("notes") or []):
            note_scan = scan_untrusted(note, max_chars=2000)
            if note_scan.flagged:
                matches += [f"notes[{index}]:{m}" for m in note_scan.matches]
                sources.append(f"notes[{index}]")
                hidden += note_scan.hidden_characters
            clean_notes.append(note_scan.sanitized)
        clean_lead = {**lead, "need": need_scan.sanitized, "notes": clean_notes}
        pre_snapshot = {k: lead.get(k) for k in ("id", "stage", "score", "category", "need_summary", "updated_at")}
        return {
            "lead": clean_lead, "pre_snapshot": pre_snapshot, "request": req_scan.sanitized or DEFAULT_REQUEST,
            "injection": _inj(matches, hidden, sorted(set(sources))), "tool_calls": ["get_lead"],
        }

    def research(state: AgentState) -> dict[str, Any]:
        run_id, lead, request = state["run_id"], state["lead"], state.get("request", "")
        assert lead is not None
        query = (lead.get("need") or request).strip()[:300]
        docs = tools.call("search_documents", {"query": query, "top_k": 3}, run_id=run_id, actor="agent", lead_id=lead["id"])
        documents = docs.get("results", [])[:3] if docs.get("ok") else []
        injection = dict(state.get("injection") or _inj([], 0, []))
        doc_matches = list(docs.get("injection_matches") or [])
        for i, doc in enumerate(documents):
            if doc.get("injection_flagged"):
                doc_matches.append(f"documents[{i}]:injection_flagged")
        if doc_matches:
            injection["flagged"] = True
            injection["matches"] = list(dict.fromkeys(injection.get("matches", []) + doc_matches))
            injection["sources"] = sorted(set(injection.get("sources", []) + ["documents"]))
        tool_calls = ["get_lead", "search_documents"]

        invoice = None
        if re.search(r"\binvoice|receipt", request, re.I):
            path_match = _INVOICE_PATH_RE.search(request)
            file_path = lead.get("invoice_file") or (path_match.group(0) if path_match else None)
            if file_path:
                inv = tools.call("extract_invoice", {"file_path": file_path}, run_id=run_id, actor="agent", lead_id=lead["id"])
                invoice = {
                    "ok": bool(inv.get("ok")), "status": inv.get("status"), "needs_review": bool(inv.get("needs_review")),
                    "flagged_fields": inv.get("flagged_fields") or [], "error": inv.get("error"), "code": inv.get("code"),
                    "extraction": inv.get("extraction"),
                }
                tool_calls.append("extract_invoice")
        return {"documents": documents, "docs_source": docs.get("source", "local_kb"), "invoice": invoice, "injection": injection, "tool_calls": tool_calls}

    def qualify(state: AgentState) -> dict[str, Any]:
        run_id, lead = state["run_id"], state["lead"]
        assert lead is not None
        plan = planner.plan(
            lead=lead, request=state.get("request", DEFAULT_REQUEST),
            documents=state.get("documents", []), injection_flagged=bool((state.get("injection") or {}).get("flagged")),
        )
        if state.get("invoice"):
            inv = state["invoice"]
            if inv.get("needs_review"):
                plan["risks"] = list(dict.fromkeys(list(plan.get("risks", [])) + ["invoice_needs_review"]))
            elif inv.get("ok") is False:
                plan["risks"] = list(dict.fromkeys(list(plan.get("risks", [])) + ["invoice_extraction_failed"]))
        store.add_activity(
            run_id=run_id, actor="agent", tool_name="qualify_lead", arguments={"lead_id": lead["id"], "planner": plan.get("planner_model")},
            status="ok", lead_id=lead["id"], outcome={k: plan.get(k) for k in ("score", "category", "recommended_stage", "budget_fit", "timeline_fit", "risks")},
        )
        return {"plan": plan, "tool_calls": list(state.get("tool_calls", [])) + ["qualify_lead"]}

    def propose(state: AgentState) -> dict[str, Any]:
        run_id, lead, plan = state["run_id"], state["lead"], state["plan"]
        assert lead is not None and plan is not None
        proposed: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = []
        tool_calls = list(state.get("tool_calls", []))

        changes: dict[str, Any] = {}
        if lead.get("stage") != plan["recommended_stage"]:
            changes["stage"] = plan["recommended_stage"]
        if int(lead.get("score") or 0) != int(plan["score"]):
            changes["score"] = int(plan["score"])
        if lead.get("category") != plan["category"]:
            changes["category"] = plan["category"]
        summary_value = str(lead.get("need") or "")[:300]
        if summary_value and lead.get("need_summary") != summary_value:
            changes["need_summary"] = summary_value

        if changes:
            resp = tools.call(
                "propose_update_lead",
                {"lead_id": lead["id"], "changes": changes, "reason": f"Score {plan['score']} ({plan['category']}); planner {plan.get('planner_model', 'unknown')}"},
                run_id=run_id, actor="agent", lead_id=lead["id"],
            )
            tool_calls.append("propose_update_lead")
            if resp.get("ok"):
                proposed.append(resp["approval"])
            else:
                blocked.append({"tool": "update_lead", "error": resp.get("error"), "code": resp.get("code")})

        if plan.get("followup_body"):
            resp = tools.call(
                "propose_followup",
                {"lead_id": lead["id"], "subject": plan.get("followup_subject", ""), "body": plan.get("followup_body", ""), "reason": f"Follow-up for {plan['category']} lead (score {plan['score']})"},
                run_id=run_id, actor="agent", lead_id=lead["id"],
            )
            tool_calls.append("propose_followup")
            if resp.get("ok"):
                proposed.append(resp["approval"])
            else:
                blocked.append({"tool": "create_followup", "error": resp.get("error"), "code": resp.get("code")})

        return {"proposed": proposed, "blocked": blocked, "tool_calls": tool_calls}

    def await_approval(state: AgentState) -> dict[str, Any]:
        payload = {
            "type": "approval_required",
            "run_id": state["run_id"],
            "lead_id": state["lead_id"],
            "approvals": [public_approval(a) for a in state.get("proposed", [])],
            "message": "Nothing has been written to the CRM yet. Approve or reject each action to continue.",
        }
        decision = interrupt(payload)
        if isinstance(decision, dict):
            decisions = decision.get("decisions") if isinstance(decision.get("decisions"), dict) else {}
            decided_by = str(decision.get("decided_by") or "human")[:80]
            note = decision.get("note")
        else:
            decisions, decided_by, note = {}, "human", None
        # Only ids belonging to this run can be acted on; anything else is ignored.
        valid_ids = {a["id"] for a in state.get("proposed", [])}
        clean = {aid: (str(dec).strip().lower() if str(dec).strip().lower() in ("approve", "reject") else "reject") for aid, dec in decisions.items() if aid in valid_ids}
        return {"decisions": clean, "decided_by": decided_by, "decision_note": note}

    def apply(state: AgentState) -> dict[str, Any]:
        run_id, lead_id = state["run_id"], state["lead_id"]
        results: list[dict[str, Any]] = []
        tool_calls = list(state.get("tool_calls", []))
        for approval in state.get("proposed", []):
            approval_id = approval["id"]
            decision = (state.get("decisions") or {}).get(approval_id, "reject")  # missing decision => safe default: reject
            resp = tools.call(
                "decide_approval",
                {"approval_id": approval_id, "decision": decision, "decided_by": state.get("decided_by", "human"), "note": state.get("decision_note")},
                run_id=run_id, actor="human", lead_id=lead_id,
            )
            tool_calls.append("decide_approval")
            approval_obj = resp.get("approval") or {}
            execution = approval_obj.get("execution_result")
            execution_error = execution.get("error") if isinstance(execution, dict) else None
            results.append({
                "approval_id": approval_id, "tool_name": approval["tool_name"], "decision": decision,
                "executed": bool(resp.get("executed")), "already_decided": bool(resp.get("already_decided")),
                "final_status": approval_obj.get("status"),
                "result": resp.get("result") or execution, "error": resp.get("error") or execution_error,
            })
        return {"results": results, "tool_calls": tool_calls}

    def finalize(state: AgentState) -> dict[str, Any]:
        lead_id = state["lead_id"]
        if state.get("error"):
            return {"status": "failed", "lead_after": None}
        lead_after = store.get_lead(lead_id)
        plan = state.get("plan") or {}
        injection = state.get("injection") or {}
        lines: list[str] = []
        lines.append(f"Lead {lead_id} ({lead_after.get('company') if lead_after else 'unknown'}): score {plan.get('score')}/100 ({plan.get('category')}), recommended stage '{plan.get('recommended_stage')}'.")
        if plan.get("rationale"):
            lines.append(f"Why: {plan.get('rationale')}")
        docs = state.get("documents") or []
        safe_docs = [d for d in docs if not d.get("injection_flagged")]
        if safe_docs:
            cites = "; ".join(dict.fromkeys(f"[{d.get('title')}, p. {d.get('page')}]" for d in safe_docs))
            lines.append(f"Sources checked ({state.get('docs_source', 'local_kb')}): {cites}.")
        elif docs:
            lines.append("Retrieved passages were quarantined because they contained suspicious instructions; no document content was used.")
        else:
            lines.append("No relevant documents were found for this lead.")
        if state.get("invoice"):
            inv = state["invoice"]
            if inv.get("ok"):
                lines.append(f"Invoice extraction: status {inv.get('status')}, needs_review={inv.get('needs_review')}.")
            else:
                lines.append(f"Invoice extraction was not completed ({inv.get('code') or 'error'}): {inv.get('error')}.")
        if injection.get("flagged"):
            lines.append(f"SECURITY: possible prompt injection detected in {', '.join(injection.get('sources', [])) or 'untrusted text'} ({', '.join(injection.get('matches', [])[:4])}); those instructions were ignored.")
        results = state.get("results") or []
        if results:
            for r in results:
                outcome = "executed" if r.get("executed") else (
                    f"already decided earlier by a human ({r.get('final_status') or 'not pending'})" if r.get("already_decided")
                    else ("failed" if r.get("error") else f"rejected by human ({r.get('final_status') or 'not approved'})")
                )
                lines.append(f"Action {r['tool_name']} [{r['approval_id']}]: {outcome}.")
            if any(r["tool_name"] == "create_followup" and r.get("executed") for r in results):
                lines.append("Follow-up saved as an approved draft; email delivery is simulated (no real email was sent).")
        elif state.get("proposed"):
            lines.append("Actions were proposed but not approved; no CRM records were changed.")
        else:
            lines.append("No CRM changes were needed.")
        if state.get("blocked"):
            lines.append("Blocked proposals: " + "; ".join(f"{b['tool']} ({b.get('error')})" for b in state["blocked"]))
        return {"status": "completed", "lead_after": lead_after, "final_response": "\n".join(lines)}

    def route_after_propose(state: AgentState) -> str:
        return "await_approval" if state.get("proposed") else "finalize"

    def route_after_intake(state: AgentState) -> str:
        return "finalize" if state.get("error") else "research"

    # ------------------------------------------------------------------ graph
    graph = StateGraph(AgentState)
    graph.add_node("intake", intake)
    graph.add_node("research", research)
    graph.add_node("qualify", qualify)
    graph.add_node("propose", propose)
    graph.add_node("await_approval", await_approval)
    graph.add_node("apply", apply)
    graph.add_node("finalize", finalize)
    graph.add_edge(START, "intake")
    graph.add_conditional_edges("intake", route_after_intake, {"finalize": "finalize", "research": "research"})
    graph.add_edge("research", "qualify")
    graph.add_edge("qualify", "propose")
    graph.add_conditional_edges("propose", route_after_propose, {"await_approval": "await_approval", "finalize": "finalize"})
    graph.add_edge("await_approval", "apply")
    graph.add_edge("apply", "finalize")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=checkpointer if checkpointer is not None else MemorySaver())


class AgentService:
    """High-level wrapper used by the API, CLI and evaluation."""

    def __init__(self, store: CRMStore, tools: CRMTools, planner: Any | None = None, settings: Settings | None = None, checkpointer: Any | None = None):
        self.store = store
        self.tools = tools
        self.settings = settings or get_settings()
        self.planner = planner or build_planner(self.settings)
        self.graph = build_graph(store, tools, self.planner, checkpointer or MemorySaver())

    def start_run(self, lead_id: str, request: str | None = None) -> dict[str, Any]:
        thread_id = f"run-{uuid.uuid4().hex[:10]}"
        state: AgentState = {
            "run_id": thread_id, "lead_id": lead_id, "request": (request or DEFAULT_REQUEST)[: self.settings.max_request_chars],
            "decisions": {}, "results": [], "tool_calls": [],
        }
        config = {"configurable": {"thread_id": thread_id}}
        result = self.graph.invoke(state, config)
        return self._describe_result(thread_id, result)

    def resume_run(self, thread_id: str, decisions: dict[str, str], decided_by: str = "human", note: str | None = None) -> dict[str, Any]:
        config = {"configurable": {"thread_id": thread_id}}
        result = self.graph.invoke(Command(resume={"decisions": decisions, "decided_by": decided_by, "note": note}), config)
        return self._describe_result(thread_id, result)

    def get_run(self, thread_id: str) -> dict[str, Any] | None:
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = self.graph.get_state(config)
        if not snapshot or not snapshot.values:
            return None
        return self._describe_result(thread_id, dict(snapshot.values), snapshot=snapshot)

    @staticmethod
    def _describe_result(thread_id: str, result: dict[str, Any], snapshot: Any | None = None) -> dict[str, Any]:
        interrupt_value = None
        if result.get("__interrupt__"):
            first = result["__interrupt__"][0]
            interrupt_value = getattr(first, "value", first)
        elif snapshot is not None and getattr(snapshot, "interrupts", None):
            first = snapshot.interrupts[0]
            interrupt_value = getattr(first, "value", first)
        out: dict[str, Any] = {
            "thread_id": thread_id, "lead_id": result.get("lead_id"), "status": "awaiting_approval" if interrupt_value else result.get("status", "completed"),
            "injection": result.get("injection"), "plan": result.get("plan"), "documents": result.get("documents"),
            "docs_source": result.get("docs_source"), "invoice": result.get("invoice"), "proposed": [public_approval(a) for a in result.get("proposed", [])],
            "results": result.get("results", []), "blocked": result.get("blocked", []), "error": result.get("error"),
            "final_response": result.get("final_response"), "lead_after": result.get("lead_after"), "tool_calls": result.get("tool_calls", []),
        }
        if interrupt_value:
            out["approvals"] = interrupt_value.get("approvals", [])
            out["approval_message"] = interrupt_value.get("message")
        return out
