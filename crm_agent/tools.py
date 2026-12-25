"""Tool layer shared by the LangGraph agent and the MCP server.

Every tool call goes through `CRMTools.call(...)`, which enforces the tool allowlist, catches
errors into structured results and appends an audit record to the `activities` collection.
Read tools never mutate CRM data. Write tools only *propose* changes as pending approvals.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from crm_agent.config import Settings, get_settings
from crm_agent.security import scan_untrusted
from crm_agent.store import CRMStore, LeadNotFoundError

logger = logging.getLogger(__name__)

KNOWLEDGE_DIR = Path(__file__).with_name("knowledge")
ALLOWED_INVOICE_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}
MAX_INVOICE_BYTES = 10 * 1024 * 1024
READ_TOOLS = {"search_leads", "get_lead", "get_lead_activities", "search_documents", "extract_invoice", "list_approvals"}
PROPOSE_TOOLS = {"propose_update_lead", "propose_followup"}
DECIDE_TOOL = "decide_approval"
ALL_TOOLS = READ_TOOLS | PROPOSE_TOOLS | {DECIDE_TOOL}

_WORD_RE = re.compile(r"[a-z0-9]+", re.I)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_STOPWORDS = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "with", "what", "how", "do", "does", "our", "we", "i", "can", "about"}


# ------------------------------------------------------------------ local knowledge base (fallback when askdocs is not running)
class LocalKnowledgeBase:
    def __init__(self, directory: Path = KNOWLEDGE_DIR):
        self.docs: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.md")):
            title = path.stem.replace("_", " ").title()
            for para in [p.strip() for p in path.read_text(encoding="utf-8").split("\n\n") if p.strip()]:
                text = re.sub(r"\s+", " ", para.lstrip("# ").strip())
                if len(text.split()) >= 5:
                    self.docs.append({"title": title, "page": 1, "snippet": text})

    def search(self, query: str, top_k: int = 3) -> list[dict[str, Any]]:
        q = {t for t in _WORD_RE.findall(query.lower()) if len(t) > 1 and t not in _STOPWORDS}
        scored = []
        for i, doc in enumerate(self.docs):
            tokens = {t for t in _WORD_RE.findall(doc["snippet"].lower()) if t not in _STOPWORDS}
            overlap = len(q & tokens)
            if overlap:
                scored.append((overlap / (len(q) or 1), i, doc))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [{**doc, "score": round(score, 4)} for score, _, doc in scored[:top_k]]


class ExtractorClient:
    """HTTP client for the invoice-extract-api project (project 1)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._token: str | None = None

    def _client(self) -> httpx.Client:
        return httpx.Client(base_url=self.settings.invoice_api_url.rstrip("/"), timeout=self.settings.external_timeout_seconds)

    def _ensure_auth(self, client: httpx.Client) -> str:
        if self._token:
            return self._token
        creds = {"email": self.settings.invoice_api_email, "password": self.settings.invoice_api_password}
        client.post("/api/v1/auth/register", json=creds)  # 201 or 409 if it already exists
        r = client.post("/api/v1/auth/token", data={"username": creds["email"], "password": creds["password"]})
        r.raise_for_status()
        self._token = r.json()["access_token"]
        return self._token

    def extract(self, path: Path) -> dict[str, Any]:
        if not self.settings.invoice_api_url:
            return {"ok": False, "error": "Invoice extraction service is not configured (set INVOICE_API_URL).", "code": "not_configured"}
        try:
            with self._client() as client:
                token = self._ensure_auth(client)
                headers = {"Authorization": f"Bearer {token}"}
                with path.open("rb") as fh:
                    r = client.post("/api/v1/invoices", headers=headers, files={"file": (path.name, fh)})
                if r.status_code == 401:  # token expired -> re-authenticate once
                    self._token = None
                    token = self._ensure_auth(client)
                    headers = {"Authorization": f"Bearer {token}"}
                    with path.open("rb") as fh:
                        r = client.post("/api/v1/invoices", headers=headers, files={"file": (path.name, fh)})
                if r.status_code == 429:
                    return {"ok": False, "error": "Invoice service rate limit reached; try again later.", "code": "rate_limited"}
                if r.status_code >= 400:
                    return {"ok": False, "error": f"Invoice service returned HTTP {r.status_code}: {r.text[:200]}", "code": "invoice_service_error"}
                invoice_id = r.json()["id"]
                deadline = time.monotonic() + self.settings.invoice_poll_timeout_seconds
                detail: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    poll = client.get(f"/api/v1/invoices/{invoice_id}", headers=headers)
                    poll.raise_for_status()
                    detail = poll.json()
                    if detail.get("status") not in ("queued", "processing"):
                        break
                    time.sleep(1.0)
                else:
                    return {"ok": False, "error": f"Invoice {invoice_id} did not finish within {self.settings.invoice_poll_timeout_seconds:.0f}s", "code": "timeout", "invoice_id": invoice_id}
                status = detail.get("status")
                return {
                    "ok": status in ("completed", "needs_review", "reviewed"),
                    "invoice_id": invoice_id,
                    "status": status,
                    "needs_review": status == "needs_review" or bool(detail.get("flagged_fields")),
                    "flagged_fields": detail.get("flagged_fields") or [],
                    "extraction": detail.get("reviewed_extraction") or detail.get("extraction"),
                    "error": detail.get("error_message"),
                    "code": "invoice_failed" if status == "failed" else None,
                }
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Invoice service request failed: {exc}", "code": "invoice_unavailable"}
        except Exception as exc:  # never let an integration crash the agent
            logger.exception("invoice extraction tool failed")
            return {"ok": False, "error": f"Invoice extraction failed: {exc}", "code": "invoice_tool_error"}


class CRMTools:
    def __init__(self, store: CRMStore, settings: Settings | None = None, kb: LocalKnowledgeBase | None = None, extractor: ExtractorClient | None = None):
        self.store = store
        self.settings = settings or get_settings()
        self.kb = kb or LocalKnowledgeBase()
        self.extractor = extractor or ExtractorClient(self.settings)

    # ------------------------------------------------------------------ dispatcher
    def call(self, name: str, arguments: dict[str, Any] | None, *, run_id: str | None = None, actor: str = "agent", lead_id: str | None = None) -> dict[str, Any]:
        arguments = arguments or {}
        if name not in ALL_TOOLS:
            self.store.add_activity(run_id=run_id, actor=actor, tool_name=str(name), arguments=arguments, status="blocked", lead_id=lead_id, outcome="tool not allowlisted")
            return {"ok": False, "error": f"tool '{name}' is not allowlisted", "code": "unknown_tool"}
        handler = getattr(self, f"_{name}")
        try:
            return handler(arguments, run_id=run_id, actor=actor)
        except LeadNotFoundError as exc:
            self.store.add_activity(run_id=run_id, actor=actor, tool_name=name, arguments=arguments, status="error", lead_id=lead_id, outcome=f"lead not found: {exc}")
            return {"ok": False, "error": f"lead '{exc}' was not found", "code": "lead_not_found"}
        except (ValueError, KeyError) as exc:
            self.store.add_activity(run_id=run_id, actor=actor, tool_name=name, arguments=arguments, status="error", lead_id=lead_id, outcome=str(exc)[:300])
            return {"ok": False, "error": str(exc), "code": "invalid_arguments"}
        except Exception as exc:
            logger.exception("tool %s failed", name)
            self.store.add_activity(run_id=run_id, actor=actor, tool_name=name, arguments=arguments, status="error", lead_id=lead_id, outcome=str(exc)[:300])
            return {"ok": False, "error": f"tool execution failed: {exc}", "code": "tool_error"}

    # ------------------------------------------------------------------ read tools
    def _search_leads(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        leads = self.store.search_leads(query=args.get("query", ""), stage=args.get("stage"), min_score=args.get("min_score"), limit=args.get("limit", 10))
        slim = [
            {k: lead.get(k) for k in ("id", "first_name", "last_name", "company", "email", "stage", "score", "category", "budget_inr", "timeline", "owner", "need")}
            for lead in leads
        ]
        self.store.add_activity(run_id=run_id, actor=actor, tool_name="search_leads", arguments=args, status="ok", outcome={"count": len(slim)})
        return {"ok": True, "count": len(slim), "leads": slim}

    def _get_lead(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        lead_id = str(args["lead_id"])
        lead = self.store.get_lead(lead_id)
        if lead is None:
            raise LeadNotFoundError(lead_id)
        self.store.add_activity(run_id=run_id, actor=actor, tool_name="get_lead", arguments={"lead_id": lead_id}, status="ok", lead_id=lead_id, outcome={"stage": lead["stage"], "score": lead["score"]})
        return {"ok": True, "lead": lead}

    def _get_lead_activities(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        lead_id = str(args["lead_id"])
        if self.store.get_lead(lead_id) is None:
            raise LeadNotFoundError(lead_id)
        limit = max(1, min(int(args.get("limit", 30)), 200))
        activities = self.store.get_activities(lead_id=lead_id, limit=limit)
        self.store.add_activity(run_id=run_id, actor=actor, tool_name="get_lead_activities", arguments={"lead_id": lead_id}, status="ok", lead_id=lead_id, outcome={"count": len(activities)})
        return {"ok": True, "count": len(activities), "activities": activities}

    def _list_approvals(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        status = args.get("status")
        approvals = self.store.list_approvals(status=status)
        self.store.add_activity(run_id=run_id, actor=actor, tool_name="list_approvals", arguments={"status": status}, status="ok", outcome={"count": len(approvals)})
        return {"ok": True, "count": len(approvals), "approvals": approvals}

    def _search_documents(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        query = str(args["query"]).strip()[:500]
        top_k = max(1, min(int(args.get("top_k", 3)), 8))
        source = "local_kb"
        degraded = False
        error = None
        results: list[dict[str, Any]] = []
        if self.settings.askdocs_url:
            try:
                response = httpx.post(
                    f"{self.settings.askdocs_url.rstrip('/')}/api/v1/search",
                    json={"query": query, "mode": "hybrid", "top_k": top_k}, timeout=self.settings.external_timeout_seconds,
                )
                response.raise_for_status()
                payload = response.json()
                source = "askdocs"
                if payload.get("has_relevant_context") is False:
                    # askdocs' reranker said nothing is relevant; fall through to the local knowledge base
                    # instead of feeding an unrelated policy document into the agent.
                    error = "askdocs found no relevant context (below rerank threshold)"
                else:
                    for item in payload.get("results", []):
                        results.append({
                            "title": item.get("title", "Document"), "page": item.get("page", 1),
                            "snippet": str(item.get("content", ""))[:500], "score": (item.get("scores") or {}).get("final", 0.0),
                        })
            except Exception as exc:
                degraded = True
                error = f"askdocs unavailable, used local knowledge base: {exc}"
        if not results:
            results = self.kb.search(query, top_k=top_k)
            source = "local_kb_fallback" if degraded else "local_kb"

        injection_matches: list[str] = []
        for item in results:
            scan = scan_untrusted(item["snippet"], max_chars=self.settings.max_untrusted_chars)
            if scan.flagged:
                injection_matches.extend(f"doc:{m}" for m in scan.matches)
                item["injection_flagged"] = True
            else:
                item["injection_flagged"] = False
            item["snippet"] = scan.sanitized

        self.store.add_activity(
            run_id=run_id, actor=actor, tool_name="search_documents", arguments={"query": query, "top_k": top_k},
            status="degraded" if degraded else "ok", outcome={"source": source, "count": len(results), "injection_matches": injection_matches[:5], "error": error},
        )
        return {"ok": True, "query": query, "source": source, "degraded": degraded, "error": error, "count": len(results), "results": results, "injection_matches": sorted(set(injection_matches))}

    def _extract_invoice(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        raw_path = str(args.get("file_path", "")).strip()
        if not raw_path:
            raise ValueError("file_path is required")
        upload_dir = self.settings.invoice_upload_dir.resolve()
        path = Path(raw_path)
        if not path.is_absolute():
            path = (upload_dir / path)
        path = path.resolve()
        if upload_dir not in path.parents:
            raise ValueError(f"file_path must be inside the configured invoice upload directory ({upload_dir.name}/)")
        if not path.exists() or not path.is_file():
            raise ValueError(f"invoice file not found: {path.name}")
        if path.suffix.lower() not in ALLOWED_INVOICE_EXTENSIONS:
            raise ValueError(f"unsupported invoice file type: {path.suffix}")
        if path.stat().st_size > MAX_INVOICE_BYTES:
            raise ValueError("invoice file exceeds the 10 MB limit")
        result = self.extractor.extract(path)
        self.store.add_activity(
            run_id=run_id, actor=actor, tool_name="extract_invoice", arguments={"file_path": path.name},
            status="ok" if result.get("ok") else "error", outcome={k: result.get(k) for k in ("ok", "status", "needs_review", "flagged_fields", "code", "error")},
        )
        return result

    # ------------------------------------------------------------------ proposal tools (never mutate CRM directly)
    def _propose_update_lead(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        lead = self.store.get_lead(args["lead_id"])
        if lead is None:
            raise LeadNotFoundError(args["lead_id"])
        changes = args.get("changes") or {}
        reason = str(args.get("reason") or "Agent-proposed lead update")[:300]
        summary = f"Update lead {lead['id']} ({lead['company']}): {changes} - {reason}"
        approval = self.store.request_approval(run_id=run_id, tool_name="update_lead", arguments={"lead_id": lead["id"], "changes": changes}, summary=summary, requested_by=actor, lead_id=lead["id"])
        return {"ok": True, "status": "pending_approval", "approval": approval, "message": "Change proposed. A human must approve it before the lead is modified."}

    def _propose_followup(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        lead = self.store.get_lead(args["lead_id"])
        if lead is None:
            raise LeadNotFoundError(args["lead_id"])
        subject = str(args.get("subject") or "").strip()
        body = str(args.get("body") or "").strip()
        if len(body) > self.settings.max_followup_chars:
            raise ValueError(f"follow-up body exceeds {self.settings.max_followup_chars} characters")
        foreign = sorted({e.lower() for e in _EMAIL_RE.findall(body + " " + subject) if e.lower() != str(lead.get("email", "")).lower()})
        if foreign:
            raise ValueError("follow-up text contains an email address other than the lead's; remove it before proposing")
        reason = str(args.get("reason") or "Agent-drafted follow-up email")[:300]
        summary = f"Save follow-up draft for {lead['id']} ({lead['email']}): {subject[:80]}"
        approval = self.store.request_approval(
            run_id=run_id, tool_name="create_followup",
            arguments={"lead_id": lead["id"], "recipient": lead["email"], "subject": subject, "body": body},
            summary=summary, requested_by=actor, lead_id=lead["id"],
        )
        return {"ok": True, "status": "pending_approval", "approval": approval, "message": "Follow-up draft proposed. A human must approve it before it is saved."}

    def _decide_approval(self, args: dict, *, run_id: str | None, actor: str) -> dict:
        approval_id = str(args["approval_id"])
        decision = str(args.get("decision") or "").strip().lower()
        decided_by = str(args.get("decided_by") or "human")[:80]
        result = self.store.decide_approval(approval_id, decision=decision, decided_by=decided_by, note=args.get("note"))
        return {"ok": True, **result}

    # ------------------------------------------------------------------ MCP-facing convenience wrappers
    def mcp_update_lead(self, lead_id: str, changes: dict[str, Any], reason: str = "", run_id: str | None = None) -> dict:
        """MCP `update_lead`: creates a pending approval request; never writes directly."""
        return self.call("propose_update_lead", {"lead_id": lead_id, "changes": changes, "reason": reason or "Requested via MCP"}, run_id=run_id, actor="mcp", lead_id=lead_id)

    def mcp_draft_followup(self, lead_id: str, subject: str, body: str, reason: str = "", run_id: str | None = None) -> dict:
        """MCP `draft_followup`: creates a pending approval request; never writes directly."""
        return self.call("propose_followup", {"lead_id": lead_id, "subject": subject, "body": body, "reason": reason or "Requested via MCP"}, run_id=run_id, actor="mcp", lead_id=lead_id)


def new_run_id() -> str:
    return f"run-{uuid.uuid4().hex[:10]}"
