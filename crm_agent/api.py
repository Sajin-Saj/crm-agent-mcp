"""FastAPI control plane for the CRM agent: leads, runs, human approvals and the audit log."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from crm_agent.agent import AgentService
from crm_agent.config import Settings, get_settings
from crm_agent.store import CRMStore
from crm_agent.tools import CRMTools

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("crm_agent")


class RunRequest(BaseModel):
    lead_id: str = Field(min_length=1, max_length=40)
    request: str | None = Field(default=None, max_length=2000)


class ResumeRequest(BaseModel):
    decisions: dict[str, Literal["approve", "reject"]] = Field(default_factory=dict)
    decided_by: str = Field(default="human", max_length=80)
    note: str | None = Field(default=None, max_length=500)


class ApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    decided_by: str = Field(default="human", max_length=80)
    note: str | None = Field(default=None, max_length=500)


class LeadCreate(BaseModel):
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(default="", max_length=80)
    title: str = Field(default="", max_length=120)
    company: str = Field(default="", max_length=120)
    email: str = Field(min_length=5, max_length=200, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone: str = Field(default="", max_length=40)
    source: str = Field(default="manual", max_length=40)
    budget_inr: int = Field(default=0, ge=0)
    timeline: str = Field(default="unknown", max_length=30)
    owner: str = Field(default="unassigned", max_length=60)
    need: str = Field(default="", max_length=500)
    notes: list[str] = Field(default_factory=list, max_length=20)
    tags: list[str] = Field(default_factory=list, max_length=10)


def create_app(mongo_client: Any | None = None, settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = settings or get_settings()
        client = mongo_client
        owns_client = client is None
        if client is None:
            from pymongo import MongoClient

            client = MongoClient(cfg.mongo_url, serverSelectionTimeoutMS=4000)
            client.admin.command("ping")
        store = CRMStore(client[cfg.mongo_db])
        if store.is_empty() and cfg.auto_seed_if_empty:
            store.reset(seed=True)
            logger.info("seeded demo CRM with invented leads")
        tools = CRMTools(store, cfg)
        app.state.settings = cfg
        app.state.mongo = client
        app.state.store = store
        app.state.tools = tools
        app.state.service = AgentService(store, tools, settings=cfg)
        yield
        if owns_client:
            client.close()

    app = FastAPI(title="crm-agent-mcp", version="0.1.0", description="Human-in-the-loop CRM agent API (LangGraph + MCP + MongoDB).", lifespan=lifespan)

    def svc(request: Request) -> AgentService:
        return request.app.state.service

    def store_dep(request: Request) -> CRMStore:
        return request.app.state.store

    # ------------------------------------------------------------------ system
    @app.get("/healthz", tags=["system"])
    def healthz(request: Request) -> dict[str, Any]:
        mongo_ok = True
        try:
            request.app.state.mongo.admin.command("ping")
        except Exception:
            mongo_ok = False
        cfg: Settings = request.app.state.settings
        return {"status": "ok" if mongo_ok else "degraded", "mongo": mongo_ok, "planner": request.app.state.service.planner.name, "agent_llm_provider": cfg.agent_llm_provider, "auto_write": False}

    # ------------------------------------------------------------------ leads (read + human create)
    @app.get("/api/leads", tags=["leads"])
    def list_leads(store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        leads = store.list_leads()
        return {"total": len(leads), "leads": leads}

    @app.post("/api/leads", status_code=status.HTTP_201_CREATED, tags=["leads"])
    def create_lead(payload: LeadCreate, store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        return store.add_human_lead(payload.model_dump())

    @app.get("/api/leads/{lead_id}", tags=["leads"])
    def get_lead(lead_id: str, store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        lead = store.get_lead(lead_id)
        if lead is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Lead not found")
        return {"lead": lead, "followups": store.get_followups(lead_id), "activities": store.get_activities(lead_id=lead_id, limit=100)}

    @app.get("/api/activities", tags=["audit"])
    def workspace_activities(
        lead_id: str | None = None, run_id: str | None = None, limit: int = Query(200, ge=1, le=1000), store: CRMStore = Depends(store_dep),
    ) -> dict[str, Any]:
        activities = store.get_activities(lead_id=lead_id, run_id=run_id, limit=limit)
        return {"total": len(activities), "activities": activities}

    @app.get("/api/leads/{lead_id}/activities", tags=["audit"])
    def lead_activities(lead_id: str, limit: int = Query(100, ge=1, le=500), store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        if store.get_lead(lead_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Lead not found")
        activities = store.get_activities(lead_id=lead_id, limit=limit)
        return {"lead_id": lead_id, "total": len(activities), "activities": activities}

    @app.get("/api/leads/{lead_id}/followups", tags=["leads"])
    def lead_followups(lead_id: str, store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        if store.get_lead(lead_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Lead not found")
        followups = store.get_followups(lead_id)
        return {"lead_id": lead_id, "total": len(followups), "followups": followups}

    # ------------------------------------------------------------------ agent runs
    @app.post("/api/runs", tags=["runs"])
    def start_run(payload: RunRequest, service: AgentService = Depends(svc)) -> dict[str, Any]:
        result = service.start_run(payload.lead_id, payload.request)
        if result.get("error") and result.get("status") == "failed" and "not found" in str(result["error"]).lower():
            raise HTTPException(status.HTTP_404_NOT_FOUND, result["error"])
        return result

    @app.get("/api/runs/{thread_id}", tags=["runs"])
    def get_run(thread_id: str, service: AgentService = Depends(svc)) -> dict[str, Any]:
        run = service.get_run(thread_id)
        if run is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
        return run

    @app.post("/api/runs/{thread_id}/resume", tags=["runs"])
    def resume_run(thread_id: str, payload: ResumeRequest, service: AgentService = Depends(svc)) -> dict[str, Any]:
        run = service.get_run(thread_id)
        if run is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
        if run.get("status") != "awaiting_approval":
            raise HTTPException(status.HTTP_409_CONFLICT, f"Run is not awaiting approval (status={run.get('status')})")
        return service.resume_run(thread_id, payload.decisions, decided_by=payload.decided_by, note=payload.note)

    # ------------------------------------------------------------------ approvals (the human gate)
    @app.get("/api/approvals", tags=["approvals"])
    def list_approvals(status_filter: str | None = Query(None, alias="status"), store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        approvals = store.list_approvals(status=status_filter)
        return {"total": len(approvals), "approvals": approvals}

    @app.get("/api/approvals/{approval_id}", tags=["approvals"])
    def get_approval(approval_id: str, store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        approval = store.get_approval(approval_id)
        if approval is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Approval not found")
        return approval

    @app.post("/api/approvals/{approval_id}/decide", tags=["approvals"])
    def decide_approval(approval_id: str, payload: ApprovalDecision, store: CRMStore = Depends(store_dep)) -> dict[str, Any]:
        try:
            approval = store.get_approval(approval_id)
            if approval is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Approval not found")
            return store.decide_approval(approval_id, decision=payload.decision, decided_by=payload.decided_by, note=payload.note)
        except ValueError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    return app


app = create_app()
