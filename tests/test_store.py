"""Store tests: seed data, search, approval-gated writes, audit log."""
import pytest

from crm_agent.store import AGENT_STAGES, ApprovalError, LeadNotFoundError, clean_changes


def test_seed_and_search(store):
    assert len(store.list_leads()) == 12
    assert store.get_lead("L-1001")["company"] == "Helios Logistics"
    assert store.get_lead("L-9999") is None
    assert [l["id"] for l in store.search_leads(query="Helios")] == ["L-1001"]
    assert "L-1004" in [l["id"] for l in store.search_leads(min_score=0, limit=50)]
    high = store.search_leads(min_score=35)
    assert all(l["score"] >= 35 for l in high)
    assert {l["id"] for l in store.search_leads(stage="new")} >= {"L-1001", "L-1003"}
    assert store.search_leads(query="zzzznotfound") == []
    # regex metacharacters in queries are escaped, not interpreted
    assert store.search_leads(query=".*") == []


def test_clean_changes_allowlist_and_limits():
    assert clean_changes({"stage": "qualified", "score": 91.6, "category": "hot", "need_summary": " x "}) == {
        "stage": "qualified", "score": 92, "category": "hot", "need_summary": "x"
    }
    for bad in ({"stage": "won"}, {"stage": "lost"}, {"score": 101}, {"score": -1}, {"score": True}, {"category": "platinum"}, {"need_summary": ""}, {"owner": "someone"}, {}, {"email": "x@y.z"}):
        with pytest.raises(ApprovalError):
            clean_changes(bad)
    assert "won" not in AGENT_STAGES and "lost" not in AGENT_STAGES


def test_approval_gates_writes(store):
    before = store.get_lead("L-1002")
    approval = store.request_approval(
        run_id="run-test", tool_name="update_lead",
        arguments={"lead_id": "L-1002", "changes": {"stage": "qualified", "score": 61, "category": "warm"}},
        summary="Update lead", requested_by="agent",
    )
    assert approval["status"] == "pending"
    # nothing changed yet
    assert store.get_lead("L-1002") == before
    assert store.list_approvals(status="pending")[0]["id"] == approval["id"]
    # rejecting changes nothing
    rejected = store.decide_approval(approval["id"], "reject", decided_by="manager", note="not now")
    assert rejected["executed"] is False and rejected["approval"]["status"] == "rejected"
    assert store.get_lead("L-1002") == before

    second = store.request_approval(
        run_id="run-test", tool_name="update_lead",
        arguments={"lead_id": "L-1002", "changes": {"stage": "qualified", "score": 61, "category": "warm"}},
        summary="Update lead", requested_by="agent",
    )
    executed = store.decide_approval(second["id"], "approve", decided_by="manager")
    assert executed["executed"] is True and executed["approval"]["status"] == "executed"
    after = store.get_lead("L-1002")
    assert (after["stage"], after["score"], after["category"]) == ("qualified", 61, "warm")
    assert after["updated_at"] != before["updated_at"] or after["stage"] != before["stage"]

    # idempotent: approving again (or rejecting) never re-executes
    again = store.decide_approval(second["id"], "approve", decided_by="manager")
    assert again["already_decided"] is True and again["executed"] is False
    again2 = store.decide_approval(second["id"], "reject", decided_by="someone-else")
    assert again2["already_decided"] is True
    assert store.get_lead("L-1002")["score"] == 61


def test_request_approval_validates_inputs(store):
    with pytest.raises(LeadNotFoundError):
        store.request_approval(run_id="r", tool_name="update_lead", arguments={"lead_id": "L-9999", "changes": {"score": 5}}, summary="x")
    with pytest.raises(ApprovalError):
        store.request_approval(run_id="r", tool_name="delete_everything", arguments={}, summary="x")
    with pytest.raises(ApprovalError):
        store.request_approval(run_id="r", tool_name="create_followup", arguments={"lead_id": "L-1001", "recipient": "attacker@evil.example", "subject": "Hi", "body": "Body"}, summary="x")
    with pytest.raises(ApprovalError):
        store.request_approval(run_id="r", tool_name="create_followup", arguments={"lead_id": "L-1001", "subject": "", "body": ""}, summary="x")
    with pytest.raises(ApprovalError):
        store.decide_approval("APR-doesnotexist", "approve")
    with pytest.raises(ApprovalError):
        store.decide_approval("APR-doesnotexist", "maybe")


def test_followup_requires_approval_and_is_audited(store):
    approval = store.request_approval(
        run_id="run-f", tool_name="create_followup",
        arguments={"lead_id": "L-1001", "subject": "Next steps", "body": "Hello Asha"}, summary="Draft", requested_by="mcp",
    )
    assert store.get_followups("L-1001") == []
    result = store.decide_approval(approval["id"], "approve", decided_by="human")
    assert result["executed"] is True
    followups = store.get_followups("L-1001")
    assert len(followups) == 1
    assert followups[0]["to"] == "asha.menon@helios-logistics.example"
    assert followups[0]["approval_id"] == approval["id"]
    assert followups[0]["delivery"].startswith("simulated")
    activities = store.get_activities(lead_id="L-1001")
    statuses = [(a["tool_name"], a["status"]) for a in activities]
    assert ("create_followup", "pending_approval") in statuses
    assert ("create_followup", "executed") in statuses


def test_get_missing_approval_returns_none(store):
    assert store.get_approval("APR-nope") is None
