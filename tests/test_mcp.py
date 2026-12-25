"""MCP protocol tests using FastMCP's in-process client."""
import pytest
from fastmcp import Client

from crm_agent import mcp_server


@pytest.fixture()
def wired(store, tools):
    mcp_server._state.clear()
    mcp_server._state.update({"store": store, "tools": tools})
    yield store
    mcp_server._state.clear()


async def test_mcp_tools_are_listed(wired):
    async with Client(mcp_server.mcp) as client:
        tools = await client.list_tools()
    names = {t.name for t in tools}
    assert {"search_leads", "get_lead", "update_lead", "draft_followup", "search_documents", "extract_invoice", "get_lead_activities", "list_approvals"} <= names


async def test_mcp_search_and_update_lead_requires_approval(wired):
    async with Client(mcp_server.mcp) as client:
        result = await client.call_tool("search_leads", {"query": "Helios"})
        data = result.data if hasattr(result, "data") else result
        if isinstance(data, str):
            import json

            data = json.loads(data)
        assert data["ok"] is True and data["leads"][0]["id"] == "L-1001"

        proposal = await client.call_tool("update_lead", {"lead_id": "L-1001", "changes": {"stage": "qualified", "score": 80, "category": "hot"}, "reason": "mcp test"})
        pdata = proposal.data if hasattr(proposal, "data") else proposal
        if isinstance(pdata, str):
            import json

            pdata = json.loads(pdata)
        assert pdata["ok"] is True and pdata["status"] == "pending_approval"
        approval_id = pdata["approval"]["id"]
        # MCP tool did not modify the lead
        assert wired.get_lead("L-1001")["stage"] == "new"

        # invalid stage is rejected over MCP as well
        bad = await client.call_tool("update_lead", {"lead_id": "L-1001", "changes": {"stage": "won"}})
        bdata = bad.data if hasattr(bad, "data") else bad
        if isinstance(bdata, str):
            import json

            bdata = json.loads(bdata)
        assert bdata["ok"] is False

        # approvals endpoint: approving executes the pending change
        result = wired.decide_approval(approval_id, "approve", decided_by="human")
        assert result["executed"] is True
        assert wired.get_lead("L-1001")["stage"] == "qualified"


async def test_mcp_documents_and_activity_tools(wired):
    async with Client(mcp_server.mcp) as client:
        docs = await client.call_tool("search_documents", {"query": "Growth plan price per month", "top_k": 2})
        ddata = docs.data if hasattr(docs, "data") else docs
        if isinstance(ddata, str):
            import json

            ddata = json.loads(ddata)
        assert ddata["ok"] is True and ddata["source"] == "local_kb"
        assert any("40,000" in r["snippet"] for r in ddata["results"])

        activities = await client.call_tool("get_lead_activities", {"lead_id": "L-1001", "limit": 10})
        adata = activities.data if hasattr(activities, "data") else activities
        if isinstance(adata, str):
            import json

            adata = json.loads(adata)
        assert adata["ok"] is True
        # search_documents is a global read (no lead_id), so it appears in the workspace audit log
        assert any(a["tool_name"] == "search_documents" and a["actor"] == "mcp" for a in wired.get_activities())
        assert all(a["lead_id"] == "L-1001" for a in adata["activities"])
