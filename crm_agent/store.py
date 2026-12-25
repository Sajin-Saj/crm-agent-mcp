"""MongoDB-backed CRM store with an approval-gated write path and an append-only activity log.

No lead or follow-up is modified by the agent or MCP tools directly. They create a pending
approval; only `decide_approval(..., "approve", decided_by=...)` executes the change.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

from pymongo.errors import PyMongoError

from crm_agent.seed_data import seed_leads

ALLOWED_UPDATE_FIELDS = {"stage", "score", "category", "need_summary"}
AGENT_STAGES = {"contacted", "qualified", "proposal"}  # agents can never set won/lost
CATEGORIES = {"hot", "warm", "cold"}
WRITE_TOOLS = {"update_lead", "create_followup"}


class LeadNotFoundError(LookupError):
    pass


class ApprovalError(ValueError):
    pass


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Validate and coerce proposed lead changes against a strict allowlist."""
    if not isinstance(changes, dict) or not changes:
        raise ApprovalError("changes must be a non-empty object")
    cleaned: dict[str, Any] = {}
    for key, value in changes.items():
        if key not in ALLOWED_UPDATE_FIELDS:
            raise ApprovalError(f"field '{key}' is not allowed; allowed: {sorted(ALLOWED_UPDATE_FIELDS)}")
        if key == "stage":
            if value not in AGENT_STAGES:
                raise ApprovalError(f"stage must be one of {sorted(AGENT_STAGES)} (won/lost require a human to set manually in the CRM)")
            cleaned["stage"] = value
        elif key == "score":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ApprovalError("score must be an integer between 0 and 100")
            score = int(round(float(value)))
            if not 0 <= score <= 100:
                raise ApprovalError("score must be between 0 and 100")
            cleaned["score"] = score
        elif key == "category":
            if value not in CATEGORIES:
                raise ApprovalError(f"category must be one of {sorted(CATEGORIES)}")
            cleaned["category"] = value
        elif key == "need_summary":
            text = str(value or "").strip()
            if not text:
                raise ApprovalError("need_summary cannot be empty")
            cleaned["need_summary"] = text[:300]
    return cleaned


class CRMStore:
    def __init__(self, db: Any):
        self.db = db
        self.leads = db.leads
        self.activities = db.activities
        self.approvals = db.approvals
        self.followups = db.followups

    # ------------------------------------------------------------------ setup
    def reset(self, seed: bool = True) -> None:
        for name in ("leads", "activities", "approvals", "followups"):
            self.db.drop_collection(name)
        self.leads = self.db.leads
        self.activities = self.db.activities
        self.approvals = self.db.approvals
        self.followups = self.db.followups
        self.leads.create_index("stage")
        self.activities.create_index("run_id")
        self.activities.create_index("lead_id")
        self.approvals.create_index("status")
        if seed:
            docs = seed_leads()
            for doc in docs:
                doc["_id"] = doc.pop("id")  # lead id is the Mongo _id
            self.leads.insert_many(docs)

    def is_empty(self) -> bool:
        return self.leads.count_documents({}) == 0

    # ------------------------------------------------------------------ reads
    @staticmethod
    def _public(doc: dict | None) -> dict | None:
        if doc is None:
            return None
        out = dict(doc)
        out.pop("_id", None)
        if "id" not in out and "_id" in doc:
            out["id"] = str(doc["_id"])
        return out

    def get_lead(self, lead_id: str) -> dict | None:
        return self._public(self.leads.find_one({"_id": lead_id}))

    def list_leads(self, limit: int = 50) -> list[dict]:
        return [self._public(d) for d in self.leads.find({}).sort([("score", -1), ("budget_inr", -1)]).limit(limit)]

    def search_leads(self, query: str = "", stage: str | None = None, min_score: int | None = None, limit: int = 10) -> list[dict]:
        filt: dict[str, Any] = {}
        query = (query or "").strip()
        if query:
            pattern = re.compile(re.escape(query), re.I)
            clauses: list[dict] = []
            for field in ("first_name", "last_name", "company", "email", "need", "owner"):
                clauses.append({field: pattern})
            clauses.append({"notes": pattern})
            clauses.append({"tags": pattern})
            clauses.append({"category": pattern})
            filt["$or"] = clauses
        if stage:
            filt["stage"] = stage
        if min_score is not None:
            filt["score"] = {"$gte": int(min_score)}
        limit = max(1, min(int(limit), 50))
        return [self._public(d) for d in self.leads.find(filt).sort([("score", -1), ("budget_inr", -1)]).limit(limit)]

    def get_followups(self, lead_id: str) -> list[dict]:
        return [self._public(d) for d in self.followups.find({"lead_id": lead_id}).sort("created_at", 1)]

    # ------------------------------------------------------------------ audit log
    def add_activity(
        self, *, run_id: str | None, actor: str, tool_name: str, arguments: dict | None = None,
        status: str = "ok", lead_id: str | None = None, approval_id: str | None = None, outcome: Any = None,
    ) -> str:
        doc = {
            "run_id": run_id, "lead_id": lead_id, "actor": actor, "tool_name": tool_name,
            "arguments": arguments or {}, "status": status, "approval_id": approval_id,
            "outcome": outcome, "ts": utcnow_iso(),
        }
        return str(self.activities.insert_one(doc).inserted_id)

    def get_activities(self, lead_id: str | None = None, run_id: str | None = None, limit: int = 200) -> list[dict]:
        filt: dict[str, Any] = {}
        if lead_id:
            filt["lead_id"] = lead_id
        if run_id:
            filt["run_id"] = run_id
        docs = list(self.activities.find(filt).sort("ts", 1).limit(limit))
        out = []
        for d in docs:
            item = dict(d)
            item["id"] = str(item.pop("_id"))
            out.append(item)
        return out

    # ------------------------------------------------------------------ approval workflow
    def request_approval(
        self, *, run_id: str | None, tool_name: str, arguments: dict, summary: str,
        requested_by: str = "agent", lead_id: str | None = None,
    ) -> dict:
        if tool_name not in WRITE_TOOLS:
            raise ApprovalError(f"tool '{tool_name}' cannot be proposed for approval")
        if tool_name == "update_lead":
            arguments = {"lead_id": arguments["lead_id"], "changes": clean_changes(arguments["changes"])}
            lead_id = arguments["lead_id"]
            if self.leads.find_one({"_id": lead_id}) is None:
                raise LeadNotFoundError(lead_id)
        elif tool_name == "create_followup":
            lead_id = arguments["lead_id"]
            lead = self.leads.find_one({"_id": lead_id})
            if lead is None:
                raise LeadNotFoundError(lead_id)
            subject = str(arguments.get("subject") or "").strip()[:200]
            body = str(arguments.get("body") or "").strip()[:6000]
            if not subject or not body:
                raise ApprovalError("follow-up subject and body are required")
            recipient = str(arguments.get("recipient") or lead.get("email") or "").strip().lower()
            if recipient != str(lead.get("email", "")).strip().lower():
                raise ApprovalError("follow-up recipient must be the lead's email on file")
            arguments = {"lead_id": lead_id, "recipient": recipient, "subject": subject, "body": body}

        approval = {
            "id": f"APR-{uuid.uuid4().hex[:8]}", "run_id": run_id, "lead_id": lead_id, "tool_name": tool_name,
            "arguments": arguments, "summary": summary[:500], "status": "pending", "requested_by": requested_by,
            "created_at": utcnow_iso(), "decided_at": None, "decided_by": None, "decision_note": None,
            "execution_result": None,
        }
        self.approvals.insert_one({"_id": approval["id"], **{k: v for k, v in approval.items() if k != "id"}})
        self.add_activity(
            run_id=run_id, actor=requested_by, tool_name=tool_name, arguments=arguments, status="pending_approval",
            lead_id=lead_id, approval_id=approval["id"], outcome=approval["summary"],
        )
        return approval

    def get_approval(self, approval_id: str) -> dict | None:
        doc = self.approvals.find_one({"_id": approval_id})
        if doc is None:
            return None
        out = dict(doc)
        out["id"] = str(out.pop("_id"))
        return out

    def list_approvals(self, status: str | None = None) -> list[dict]:
        filt = {"status": status} if status else {}
        out = []
        for doc in self.approvals.find(filt).sort("created_at", 1):
            item = dict(doc)
            item["id"] = str(item.pop("_id"))
            out.append(item)
        return out

    def decide_approval(self, approval_id: str, decision: str, decided_by: str = "human", note: str | None = None) -> dict:
        """The ONLY place an agent- or MCP-proposed write can execute. Idempotent."""
        decision = (decision or "").strip().lower()
        if decision not in {"approve", "reject"}:
            raise ApprovalError("decision must be 'approve' or 'reject'")
        approval = self.get_approval(approval_id)
        if approval is None:
            raise ApprovalError(f"approval '{approval_id}' not found")
        if approval["status"] != "pending":
            # Already decided (e.g. the human acted via the approval API before the graph resumed): never execute twice.
            return {"approval": approval, "executed": False, "already_decided": True}
        now = utcnow_iso()
        if decision == "reject":
            self.approvals.update_one({"_id": approval_id}, {"$set": {"status": "rejected", "decided_at": now, "decided_by": decided_by, "decision_note": note}})
            self.add_activity(
                run_id=approval["run_id"], actor=decided_by, tool_name=approval["tool_name"], arguments=approval["arguments"],
                status="rejected", lead_id=approval["lead_id"], approval_id=approval_id, outcome=note or "rejected by human",
            )
            return {"approval": self.get_approval(approval_id), "executed": False, "already_decided": False}

        try:
            if approval["tool_name"] == "update_lead":
                result = self._execute_update_lead(
                    approval["arguments"]["lead_id"], approval["arguments"]["changes"],
                    actor=f"approved_by:{decided_by}", run_id=approval["run_id"], approval_id=approval_id,
                )
            else:
                result = self._execute_create_followup(
                    approval["arguments"], actor=f"approved_by:{decided_by}", run_id=approval["run_id"], approval_id=approval_id,
                )
        except (ApprovalError, LeadNotFoundError, PyMongoError) as exc:
            self.approvals.update_one({"_id": approval_id}, {"$set": {"status": "failed", "decided_at": now, "decided_by": decided_by, "decision_note": note, "execution_result": {"error": str(exc)}}})
            self.add_activity(
                run_id=approval["run_id"], actor=decided_by, tool_name=approval["tool_name"], arguments=approval["arguments"],
                status="failed", lead_id=approval["lead_id"], approval_id=approval_id, outcome=str(exc)[:300],
            )
            return {"approval": self.get_approval(approval_id), "executed": False, "already_decided": False, "error": str(exc)}

        self.approvals.update_one(
            {"_id": approval_id},
            {"$set": {"status": "executed", "decided_at": now, "decided_by": decided_by, "decision_note": note, "execution_result": result}},
        )
        return {"approval": self.get_approval(approval_id), "executed": True, "already_decided": False, "result": result}

    # ------------------------------------------------------------------ internal execution (only called from decide_approval)
    def _execute_update_lead(self, lead_id: str, changes: dict, *, actor: str, run_id: str | None, approval_id: str) -> dict:
        cleaned = clean_changes(changes)
        result = self.leads.update_one({"_id": lead_id}, {"$set": {**cleaned, "updated_at": utcnow_iso()}})
        if result.matched_count == 0:
            raise LeadNotFoundError(lead_id)
        lead = self.get_lead(lead_id)
        self.add_activity(
            run_id=run_id, actor=actor, tool_name="update_lead", arguments={"lead_id": lead_id, "changes": cleaned},
            status="executed", lead_id=lead_id, approval_id=approval_id, outcome={"updated_fields": sorted(cleaned)},
        )
        return {"lead": lead, "updated_fields": sorted(cleaned)}

    def _execute_create_followup(self, args: dict, *, actor: str, run_id: str | None, approval_id: str) -> dict:
        lead = self.get_lead(args["lead_id"])
        if lead is None:
            raise LeadNotFoundError(args["lead_id"])
        followup = {
            "id": f"FU-{uuid.uuid4().hex[:8]}", "lead_id": args["lead_id"], "to": lead["email"],
            "subject": args["subject"], "body": args["body"], "status": "approved_draft",
            "delivery": "simulated (no email sent)", "approved_by": actor, "run_id": run_id,
            "approval_id": approval_id, "created_at": utcnow_iso(),
        }
        self.followups.insert_one({"_id": followup["id"], **{k: v for k, v in followup.items() if k != "id"}})
        self.add_activity(
            run_id=run_id, actor=actor, tool_name="create_followup", arguments={"lead_id": args["lead_id"], "subject": args["subject"]},
            status="executed", lead_id=args["lead_id"], approval_id=approval_id,
            outcome={"followup_id": followup["id"], "to": followup["to"], "delivery": followup["delivery"]},
        )
        return {"followup": followup}

    def add_human_lead(self, data: dict) -> dict:
        """Direct human-only lead creation (not exposed to the agent)."""
        lead_id = data.get("id") or f"L-{uuid.uuid4().hex[:6].upper()}"
        now = utcnow_iso()
        doc = {
            "first_name": str(data["first_name"])[:80], "last_name": str(data.get("last_name", ""))[:80],
            "title": str(data.get("title", ""))[:120], "company": str(data.get("company", ""))[:120],
            "email": str(data["email"])[:200], "phone": str(data.get("phone", ""))[:40], "source": str(data.get("source", "manual"))[:40],
            "stage": "new", "score": 0, "budget_inr": int(data.get("budget_inr", 0)), "timeline": str(data.get("timeline", "unknown"))[:30],
            "category": None, "owner": str(data.get("owner", "unassigned"))[:60], "need": str(data.get("need", ""))[:500],
            "notes": [str(n)[:1000] for n in data.get("notes", [])][:20], "tags": [str(t)[:40] for t in data.get("tags", [])][:10],
            "created_at": now, "updated_at": now,
        }
        self.leads.insert_one({"_id": lead_id, **doc})
        return self.get_lead(lead_id)
