"""FastMCP server exposing the demo CRM as MCP tools.

Run over stdio (Claude Desktop / Claude Code / Cursor):
    python -m crm_agent.mcp_server
Or streamable HTTP:
    MCP_TRANSPORT=http python -m crm_agent.mcp_server      # default 127.0.0.1:8022

SAFETY: `update_lead` and `draft_followup` do NOT write to the CRM. They create a pending approval
request and return its id. A human must approve it through the API (`POST /api/approvals/{id}/decide`),
the CLI, or the dashboard before anything is changed.
"""
from __future__ import annotations

import atexit
import os
from typing import Any

from fastmcp import FastMCP

from crm_agent.config import get_settings
from crm_agent.store import CRMStore
from crm_agent.tools import CRMTools

mcp = FastMCP(
    "crm-agent-mcp",
    version="0.1.0",
    instructions=(
        "Tools for a small DEMO CRM containing invented leads. Search and read freely. "
        "update_lead and draft_followup only create PENDING approval requests - they never write directly. "
        "A human approves pending requests via the CRM approvals API or CLI."
    ),
)

_state: dict[str, Any] = {}


def _ctx() -> tuple[CRMStore, CRMTools]:
    if not _state:
        from pymongo import MongoClient

        settings = get_settings()
        client = MongoClient(settings.mongo_url, serverSelectionTimeoutMS=4000)
        client.admin.command("ping")
        store = CRMStore(client[settings.mongo_db])
        if store.is_empty() and settings.auto_seed_if_empty:
            store.reset(seed=True)
        _state.update({"client": client, "store": store, "tools": CRMTools(store, settings)})
        atexit.register(client.close)
    return _state["store"], _state["tools"]


# ---------------------------------------------------------------------- read tools
@mcp.tool(name="search_leads", version="1")
def search_leads(query: str = "", stage: str | None = None, min_score: int | None = None, limit: int = 10) -> dict:
    """Search demo CRM leads by free text, stage and minimum score. Read-only."""
    _, tools = _ctx()
    return tools.call("search_leads", {"query": query, "stage": stage, "min_score": min_score, "limit": limit}, actor="mcp")


@mcp.tool(name="get_lead", version="1")
def get_lead(lead_id: str) -> dict:
    """Fetch one lead with its notes and current qualification fields. Read-only."""
    _, tools = _ctx()
    return tools.call("get_lead", {"lead_id": lead_id}, actor="mcp", lead_id=lead_id)


@mcp.tool(name="get_lead_activities", version="1")
def get_lead_activities(lead_id: str, limit: int = 30) -> dict:
    """Return the audit log (every tool call, proposal and approval) for a lead. Read-only."""
    _, tools = _ctx()
    return tools.call("get_lead_activities", {"lead_id": lead_id, "limit": limit}, actor="mcp", lead_id=lead_id)


@mcp.tool(name="list_approvals", version="1")
def list_approvals(status: str | None = "pending") -> dict:
    """List approval requests, e.g. status='pending' | 'executed' | 'rejected' | None for all. Read-only."""
    _, tools = _ctx()
    return tools.call("list_approvals", {"status": status}, actor="mcp")


@mcp.tool(name="search_documents", version="1")
def search_documents(query: str, top_k: int = 3) -> dict:
    """Search product and policy documents (askdocs-rag if configured, else the built-in knowledge base). Read-only."""
    _, tools = _ctx()
    return tools.call("search_documents", {"query": query, "top_k": top_k}, actor="mcp")


@mcp.tool(name="extract_invoice", version="1")
def extract_invoice(file_path: str) -> dict:
    """Extract structured fields from an invoice/receipt file inside the configured uploads directory (calls invoice-extract-api). Read-only."""
    _, tools = _ctx()
    return tools.call("extract_invoice", {"file_path": file_path}, actor="mcp")


# ---------------------------------------------------------------------- approval-gated "write" tools
@mcp.tool(name="update_lead", version="1")
def update_lead(lead_id: str, changes: dict, reason: str = "") -> dict:
    """PROPOSE an update to a lead (stage/score/category/need_summary). Does NOT write: creates a pending approval
    request and returns an approval_id. A human must approve it via POST /api/approvals/{approval_id}/decide
    or the CLI before the CRM changes. Stages 'won' and 'lost' can never be proposed."""
    _, tools = _ctx()
    return tools.mcp_update_lead(lead_id=lead_id, changes=changes, reason=reason)


@mcp.tool(name="draft_followup", version="1")
def draft_followup(lead_id: str, subject: str, body: str, reason: str = "") -> dict:
    """PROPOSE a follow-up email draft for a lead. Does NOT write or send: creates a pending approval request.
    After human approval the draft is saved to the lead's record (delivery is simulated; no email is sent)."""
    _, tools = _ctx()
    return tools.mcp_draft_followup(lead_id=lead_id, subject=subject, body=body, reason=reason)


if __name__ == "__main__":
    transport = os.getenv("MCP_TRANSPORT", "stdio").strip() or "stdio"
    if transport in {"http", "streamable-http"}:
        mcp.run(transport="http", host=os.getenv("MCP_HOST", "127.0.0.1"), port=int(os.getenv("MCP_PORT", "8022")))
    else:
        mcp.run(transport="stdio")
