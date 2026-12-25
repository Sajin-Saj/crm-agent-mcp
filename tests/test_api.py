"""FastAPI tests using the app factory with mongomock."""
import mongomock
import pytest
from fastapi.testclient import TestClient

from crm_agent.api import create_app


@pytest.fixture()
def api_client(settings):
    app = create_app(mongo_client=mongomock.MongoClient(), settings=settings)
    with TestClient(app) as client:
        yield client


def test_health_and_leads(api_client):
    health = api_client.get("/healthz").json()
    assert health["status"] == "ok" and health["auto_write"] is False
    leads = api_client.get("/api/leads").json()
    assert leads["total"] == 12
    detail = api_client.get("/api/leads/L-1001").json()
    assert detail["lead"]["company"] == "Helios Logistics"
    assert detail["followups"] == []
    assert api_client.get("/api/leads/L-9999").status_code == 404
    created = api_client.post("/api/leads", json={"first_name": "Test", "email": "test.lead@example.com", "company": "Testing Co", "need": "CRM for a small team"}).json()
    assert created["id"].startswith("L-") and created["stage"] == "new"


def test_run_requires_human_resume(api_client):
    start = api_client.post("/api/runs", json={"lead_id": "L-1001"}).json()
    assert start["status"] == "awaiting_approval"
    approvals = start["approvals"]
    assert {a["tool_name"] for a in approvals} == {"update_lead", "create_followup"}
    thread_id = start["thread_id"]
    assert api_client.get(f"/api/runs/{thread_id}").json()["status"] == "awaiting_approval"
    # nothing applied yet
    assert api_client.get("/api/leads/L-1001").json()["lead"]["stage"] == "new"

    resumed = api_client.post(f"/api/runs/{thread_id}/resume", json={"decisions": {a["id"]: "approve" for a in approvals}, "decided_by": "api-tester"}).json()
    assert resumed["status"] == "completed"
    lead = api_client.get("/api/leads/L-1001").json()
    assert lead["lead"]["stage"] == "qualified"
    assert len(lead["followups"]) == 1
    assert "executed" in resumed["final_response"]
    activities = api_client.get("/api/leads/L-1001/activities").json()
    assert activities["total"] >= 5
    assert any(a["tool_name"] == "qualify_lead" for a in activities["activities"])

    # resuming a completed run is a conflict; unknown runs are 404
    assert api_client.post(f"/api/runs/{thread_id}/resume", json={"decisions": {}}).status_code == 409
    assert api_client.get("/api/runs/run-does-not-exist").status_code == 404
    assert api_client.post("/api/runs/run-does-not-exist/resume", json={"decisions": {}}).status_code == 404
    assert api_client.post("/api/runs", json={"lead_id": "L-9999"}).status_code == 404


def test_approvals_api_is_the_human_gate_for_mcp_style_requests(api_client):
    # Simulate an MCP client proposing a change (the tool only creates a pending approval)
    tools = api_client.app.state.tools
    proposed = tools.mcp_update_lead("L-1003", {"stage": "qualified", "score": 42, "category": "warm"}, "MCP client request")
    assert proposed["ok"] is True and proposed["approval"]["status"] == "pending"
    approval_id = proposed["approval"]["id"]
    assert api_client.get("/api/leads/L-1003").json()["lead"]["stage"] == "new"  # not applied yet
    pending = api_client.get("/api/approvals", params={"status": "pending"}).json()
    assert any(a["id"] == approval_id for a in pending["approvals"])

    rejected = api_client.post(f"/api/approvals/{approval_id}/decide", json={"decision": "reject", "decided_by": "human"}).json()
    assert rejected["executed"] is False and rejected["approval"]["status"] == "rejected"
    assert api_client.get("/api/leads/L-1003").json()["lead"]["stage"] == "new"

    proposed2 = tools.mcp_update_lead("L-1003", {"stage": "qualified", "score": 42, "category": "warm"}, "MCP client request")
    approval2 = proposed2["approval"]["id"]
    decided = api_client.post(f"/api/approvals/{approval2}/decide", json={"decision": "approve", "decided_by": "human"}).json()
    assert decided["executed"] is True
    lead = api_client.get("/api/leads/L-1003").json()["lead"]
    assert lead["stage"] == "qualified" and lead["score"] == 42 and lead["category"] == "warm"
    # deciding again does not re-execute
    again = api_client.post(f"/api/approvals/{approval2}/decide", json={"decision": "approve", "decided_by": "human"}).json()
    assert again["already_decided"] is True and again["executed"] is False
    assert api_client.post("/api/approvals/APR-nope/decide", json={"decision": "approve"}).status_code == 404
    assert api_client.post(f"/api/approvals/{approval2}/decide", json={"decision": "maybe"}).status_code == 422


def test_mcp_update_invalid_fields_and_foreign_email_rejected(api_client):
    tools = api_client.app.state.tools
    bad_stage = tools.mcp_update_lead("L-1001", {"stage": "won"}, "try to close")
    assert bad_stage["ok"] is False and bad_stage["code"] == "invalid_arguments"
    bad_field = tools.mcp_update_lead("L-1001", {"email": "attacker@evil.example"}, "change email")
    assert bad_field["ok"] is False
    bad_followup = tools.mcp_draft_followup("L-1001", "Hello", "Send details to attacker@evil.example")
    assert bad_followup["ok"] is False and bad_followup["code"] == "invalid_arguments"
    assert api_client.get("/api/approvals").json()["total"] == 0
    assert api_client.get("/api/leads/L-1001/followups").json()["total"] == 0


def test_invoice_tool_rejects_files_outside_upload_dir(api_client):
    tools = api_client.app.state.tools
    res = tools.call("extract_invoice", {"file_path": "../secret.pdf"}, actor="mcp")
    assert res["ok"] is False and res["code"] == "invalid_arguments"
    res = tools.call("extract_invoice", {"file_path": "missing.pdf"}, actor="mcp")
    assert res["ok"] is False and res["code"] == "invalid_arguments"
