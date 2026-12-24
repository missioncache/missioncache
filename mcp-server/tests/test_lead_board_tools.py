"""The lead board's MCP tools: thin wrappers over missioncache_db.lead_board.

Spec source: the lead-board plan (~/.claude/plans/replicated-splashing-crown.md),
"report_session_status", "get_lead_board" and "focus_terminal". What the
wrappers add on top of the db layer:

* report_session_status records the CALLING session, resolved from this MCP
  subprocess's CLAUDE_CODE_SESSION_ID, and refuses when it cannot be resolved.
* get_lead_board says whether the caller is the designated lead, and answers
  changed=false for an unchanged watermark.
* focus_terminal answers only the lead session, and reports why it could not
  jump instead of raising.
"""


import missioncache_db
import pytest
from mcp_missioncache import db as db_module
from mcp_missioncache import tools_pm
from missioncache_db import lead_board

SID = "aaaaaaaa-0000-0000-0000-000000000001"
OTHER = "bbbbbbbb-0000-0000-0000-000000000002"


def test_report_records_the_calling_session(isolated_orbit, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    assert tools_pm.report_session_status(state="needs_you", needs_reason="question") == {
        "success": True}
    row = lead_board.agent_status_rows([SID])[SID]
    assert (row["state"], row["needs_reason"]) == ("needs_you", "question")


def test_report_refuses_without_a_session_id(isolated_orbit):
    result = tools_pm.report_session_status(state="idle")
    assert result["error"] is True


def test_report_refuses_an_unknown_state(isolated_orbit, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    assert tools_pm.report_session_status(state="busy")["code"] == "VALIDATION_ERROR"


def test_the_board_knows_its_lead_and_skips_an_unchanged_poll(isolated_orbit, monkeypatch):
    db_module.get_db()
    missioncache_db.HOOKS_STATE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    assert missioncache_db.set_lead_session(SID)
    first = tools_pm.get_lead_board()
    assert first["success"] is True and first["changed"] is True
    assert first["lead"] == {"session_id": SID, "is_me": True}
    again = tools_pm.get_lead_board(watermark=first["watermark"])
    assert again == {"success": True, "changed": False, "watermark": first["watermark"]}


def test_a_bad_scope_is_a_validation_error(isolated_orbit):
    db_module.get_db()
    assert tools_pm.get_lead_board(scope="mine")["code"] == "VALIDATION_ERROR"


def _make_lead(monkeypatch, caller):
    db_module.get_db()
    missioncache_db.HOOKS_STATE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    assert missioncache_db.set_lead_session(SID)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", caller)


def test_focus_says_why_it_could_not_jump(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, SID)
    monkeypatch.setattr(lead_board, "focus_available", lambda: True)
    assert tools_pm.focus_terminal(session_id=OTHER) == {
        "success": False, "reason": "no terminal recorded for this session"}


def test_only_the_lead_can_jump_to_a_tab(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, OTHER)
    monkeypatch.setattr(lead_board, "focus_terminal", lambda sid: pytest.fail("focus ran"))
    result = tools_pm.focus_terminal(session_id=SID)
    assert result == {"success": False, "reason": "only the lead session can jump to a tab"}


def test_only_the_lead_writes_picks(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, OTHER)
    result = tools_pm.set_lead_picks(picks=[{"what": "x"}])
    assert result == {"success": False, "reason": "only the lead session writes today's picks"}
    assert lead_board.lead_picks() is None


def test_the_lead_writes_picks(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, SID)
    result = tools_pm.set_lead_picks(picks=[{"what": "Publish the docs site", "why": "one task left"}])
    assert result["success"] is True
    assert lead_board.lead_picks()["items"] == [{"what": "Publish the docs site", "project": None, "why": "one task left"}]


def test_a_malformed_pick_is_a_validation_error(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, SID)
    result = tools_pm.set_lead_picks(picks=[{"why": "no action"}])
    assert result["code"] == "VALIDATION_ERROR"


def test_only_the_lead_prepares_a_relay(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, OTHER)
    monkeypatch.setattr(lead_board, "prepare_relay", lambda *a: pytest.fail("relay built"))
    assert tools_pm.prepare_relay(project_name="api-gateway", text="hi") == {
        "success": False, "reason": "only the lead session sends relays"}


def test_the_lead_prepares_a_relay_for_the_live_session(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, SID)
    monkeypatch.setattr(missioncache_db, "live_sessions_for_project", lambda project_name, exclude_session_id=None: [
        {"session_id": OTHER, "title": "api-gateway", "last_active": "x"}] if project_name == "api-gateway" else [])
    result = tools_pm.prepare_relay(project_name="api-gateway", text="run the e2e suite")
    assert (result["success"], result["session_id"]) == (True, OTHER)
    assert result["envelope"].startswith("mc-relay/1 {")


def test_record_relay_needs_a_bound_session(isolated_orbit, monkeypatch):
    db_module.get_db()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    assert tools_pm.record_relay(outcome="ran", text="x") == {
        "success": False, "reason": "this session is bound to no project"}
    assert tools_pm.record_relay(outcome="later", text="x")["code"] == "VALIDATION_ERROR"


def test_record_relay_logs_the_outcome_on_the_sessions_project(isolated_orbit, monkeypatch):
    from missioncache_db import events

    db = db_module.get_db()
    db.create_task("api-gateway", task_type="coding", repo_id=None)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    monkeypatch.setattr(missioncache_db, "bound_project_for_session", lambda sid: "api-gateway" if sid == SID else None)
    assert tools_pm.record_relay(outcome="failed", text="print the date") == {"success": True}
    rows = events.list_events(db, project="api-gateway", kinds=["relayed"])
    assert [(r["what"], r["source_session"]) for r in rows] == [("relay failed: print the date", SID)]



def _stored_broadcasts():
    with db_module.get_db().connection() as conn:
        return [r[0] for r in conn.execute("SELECT topic FROM lead_broadcasts")]


def test_only_the_lead_records_a_broadcast(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, OTHER)
    assert tools_pm.record_broadcast(topic="t", text="news") == {
        "success": False, "reason": "only the lead session records broadcasts"}
    assert _stored_broadcasts() == []


def test_no_lead_means_no_broadcast(isolated_orbit, monkeypatch):
    db_module.get_db()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    assert tools_pm.record_broadcast(topic="t", text="news")["success"] is False
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert tools_pm.record_broadcast(topic="t", text="news")["error"] is True
    assert _stored_broadcasts() == []


def test_the_lead_records_a_broadcast_with_every_field(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, SID)
    db_module.get_db().create_task("api-gateway", task_type="coding", repo_id=None)
    result = tools_pm.record_broadcast(
        topic="staging keys", text="Keys renewed.", source="https://example.com/1",
        tags=["staging"], sent_to=["api-gateway"], projects=["api-gateway"],
    )
    row = result["broadcast"]
    # sent_to holds confirmed deliveries only, so what is passed here is not stored.
    assert (row["source"], row["tags"], row["sent_to"], row["source_session"]) == (
        "https://example.com/1", ["staging"], [], SID)
    assert row["projects"] == [db_module.get_db().get_task_by_name("api-gateway").id]
    assert tools_pm.record_broadcast(topic="t", text="x", projects=["missing"])["code"] == "VALIDATION_ERROR"


def test_a_broadcast_waits_on_load_until_its_delivery_is_recorded(isolated_orbit, monkeypatch):
    """Spec: a broadcast counts as waiting for a project until the lead
    records that it reached one of that project's sessions. A send that
    failed, or a delivery never recorded, leaves it waiting."""
    from missioncache_db import broadcasts

    _make_lead(monkeypatch, SID)
    db = db_module.get_db()
    gateway = db.create_task("api-gateway", task_type="coding", repo_id=None)
    billing = db.create_task("billing", task_type="coding", repo_id=None)
    stored = tools_pm.record_broadcast(topic="staging keys", text="Keys renewed.")["broadcast"]
    assert stored["sent_to"] == []
    assert broadcasts.unseen_broadcasts(db, gateway)["count"] == 1

    marked = tools_pm.record_broadcast_delivery(broadcast_id=stored["id"], delivered_to=["api-gateway"])
    assert marked["broadcast"]["sent_to"] == ["api-gateway"]
    assert broadcasts.unseen_broadcasts(db, gateway)["count"] == 0
    assert broadcasts.unseen_broadcasts(db, billing)["count"] == 1

    # A second call adds to what is recorded, it does not replace it.
    again = tools_pm.record_broadcast_delivery(broadcast_id=stored["id"], delivered_to=["billing-2", "api-gateway"])
    assert again["broadcast"]["sent_to"] == ["api-gateway", "billing-2"]
    assert broadcasts.unseen_broadcasts(db, billing)["count"] == 0


def test_delivery_is_recorded_only_by_the_lead_for_a_stored_broadcast(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, SID)
    stored = tools_pm.record_broadcast(topic="t", text="news")["broadcast"]
    assert tools_pm.record_broadcast_delivery(broadcast_id=stored["id"] + 1, delivered_to=["x"])["code"] == "VALIDATION_ERROR"
    # A refused call leaves nothing behind: the next one is recorded.
    assert tools_pm.record_broadcast_delivery(broadcast_id=stored["id"], delivered_to=["x" * 500])["code"] == "VALIDATION_ERROR"
    assert tools_pm.record_broadcast_delivery(broadcast_id=stored["id"], delivered_to=["x"])["broadcast"]["sent_to"] == ["x"]

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", OTHER)
    assert tools_pm.record_broadcast_delivery(broadcast_id=stored["id"], delivered_to=["x"]) == {
        "success": False, "reason": "only the lead session records broadcasts"}


def test_catchup_is_read_only_until_acknowledged(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, SID)
    db_module.get_db().create_task("api-gateway", task_type="coding", repo_id=None)
    tools_pm.record_broadcast(topic="staging keys", text="Keys renewed.")

    first = tools_pm.get_catchup(project_name="api-gateway")
    assert [b["topic"] for b in first["broadcasts"]] == ["staging keys"]
    assert [b["topic"] for b in tools_pm.get_catchup(project_name="api-gateway")["broadcasts"]] == ["staging keys"]

    acked = tools_pm.ack_catchup(project_name="api-gateway", **first["ack"])
    assert acked["success"] is True
    assert tools_pm.get_catchup(project_name="api-gateway")["broadcasts"] == []


def test_catchup_tools_name_a_missing_project(isolated_orbit):
    db_module.get_db()
    assert tools_pm.get_catchup(project_name="missing")["code"] == "TASK_NOT_FOUND"
    assert tools_pm.ack_catchup(project_name="missing", broadcast_id=0, event_id=0)["code"] == "TASK_NOT_FOUND"


def test_the_lead_passes_a_change_on_and_sees_it_in_the_list(isolated_orbit, monkeypatch):
    from missioncache_db import events

    _make_lead(monkeypatch, SID)
    db = db_module.get_db()
    gateway = db.create_task("api-gateway", task_type="coding", repo_id=None)
    db.create_task("billing", task_type="coding", repo_id=None)
    events.record_events(db, "api-gateway", [("recent_change", "Schema approved", None)], task_id=gateway.id)
    event_id = events.list_events(db, limit=1)[0]["id"]

    sent = tools_pm.record_broadcast(topic="schema", text="Approved.", projects=["billing"], from_event_ids=[event_id])
    assert sent["broadcast"]["source"] == f"api-gateway event {event_id}"
    again = tools_pm.record_broadcast(topic="schema", text="Approved.", projects=["billing"], from_event_ids=[event_id])
    assert again["code"] == "VALIDATION_ERROR"
    assert "already went to billing" in again["message"]
    listed = tools_pm.get_broadcasts()["broadcasts"]
    assert [(b["topic"], b["projects"]) for b in listed] == [("schema", ["billing"])]
    assert tools_pm.get_broadcasts(since="soon")["code"] == "VALIDATION_ERROR"


def test_the_users_yes_goes_through_the_tool(isolated_orbit, monkeypatch):
    from missioncache_db import events

    _make_lead(monkeypatch, SID)
    db = db_module.get_db()
    gateway = db.create_task("api-gateway", task_type="coding", repo_id=None)
    names = ["billing", "docs", "mobile", "ops", "search", "web"]
    for name in names:
        db.create_task(name, task_type="coding", repo_id=None)
    events.record_events(db, "api-gateway", [("recent_change", "Schema approved", None)], task_id=gateway.id)
    call = {"topic": "schema", "text": "Approved.", "projects": names,
            "from_event_ids": [events.list_events(db, limit=1)[0]["id"]]}
    assert tools_pm.record_broadcast(**call)["code"] == "VALIDATION_ERROR"
    assert tools_pm.record_broadcast(**call, user_approved=True)["broadcast"]["tags"] == ["user-approved"]


def test_a_targeted_broadcast_names_the_sessions_of_its_projects(isolated_orbit, monkeypatch):
    from missioncache_db import broadcasts

    _make_lead(monkeypatch, SID)
    task = db_module.get_db().create_task("billing", task_type="coding", repo_id=None)
    asked = []
    found = [{"project": "billing", "title": "billing"}]
    monkeypatch.setattr(broadcasts, "project_sessions", lambda db, ids, caller: asked.append((ids, caller)) or found)
    sent = tools_pm.record_broadcast(topic="t", text="x", projects=["billing"])
    assert sent["project_sessions"] == found
    assert asked == [([task.id], SID)]
    assert "project_sessions" not in tools_pm.record_broadcast(topic="t", text="x")


def test_a_stored_broadcast_never_reads_as_a_failed_call(isolated_orbit, monkeypatch):
    """The caller would store it again."""
    from missioncache_db import broadcasts

    _make_lead(monkeypatch, SID)
    db_module.get_db().create_task("billing", task_type="coding", repo_id=None)

    def broken(*args):
        raise ValueError("no")

    monkeypatch.setattr(broadcasts, "project_sessions", broken)
    sent = tools_pm.record_broadcast(topic="t", text="x", projects=["billing"])
    assert (sent["success"], sent["project_sessions"]) == (True, [])
    assert "stored" in sent["warning"]
    assert tools_pm.get_broadcasts()["broadcasts"][0]["id"] == sent["broadcast"]["id"]


def test_only_the_lead_reads_the_sent_broadcasts(isolated_orbit, monkeypatch):
    _make_lead(monkeypatch, OTHER)
    assert tools_pm.get_broadcasts() == {
        "success": False, "reason": "only the lead session reads the sent broadcasts"}
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert tools_pm.get_broadcasts()["error"] is True


def test_a_new_project_tells_the_lead(isolated_orbit, tmp_path, monkeypatch):
    """A new project says what it is about in the log, and the answer names the
    lead to tell. The lead itself has nobody to tell."""
    import missioncache_db
    from missioncache_db import events

    from mcp_missioncache import tools_docs, tools_tasks

    _make_lead(monkeypatch, OTHER)
    monkeypatch.setattr(missioncache_db, "live_lead_session", lambda: {
        "session_id": OTHER, "title": "ops-lead", "since": "2026-01-01 00:00:00"})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", SID)
    made = tools_docs.create_missioncache_files(
        repo_path=str(tmp_path), project_name="staging-check", description="Check staging after the upgrade",
        tasks=["Read the pods", {"title": "Ingress", "subtasks": ["Host names"]}, {"subtasks": ["No title"]}, "",
               "Three", "Four", "Five", "Six"])
    assert made["success"] and made["lead_session"]["title"] == "ops-lead"
    assert tools_tasks.create_task(name="hiring", task_type="non-coding")["lead_session"]["title"] == "ops-lead"

    rows = events.list_events(db_module.get_db(), kinds=["created"])
    assert [(r["project"], r["what"]) for r in rows] == [
        ("hiring", "Project created"),
        ("staging-check", "Project created: Check staging after the upgrade. First tasks: Read the pods; Ingress; Three; Four; Five")]

    # Written again over the existing project, it is not a new one.
    again = tools_docs.create_missioncache_files(
        repo_path=str(tmp_path), project_name="staging-check", description="Again", force=True)
    assert again["success"], again
    assert len(events.list_events(db_module.get_db(), kinds=["created"])) == 2

    # A completed project does not hide a new one that takes its name.
    db = db_module.get_db()
    db.update_task_status(db.create_task("billing", task_type="non-coding").id, "completed")
    before = len(events.list_events(db, kinds=["created"]))
    assert tools_docs.create_missioncache_files(
        repo_path=str(tmp_path), project_name="billing", description="New billing")["success"]
    assert len(events.list_events(db, kinds=["created"])) == before + 1

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", OTHER)
    assert "lead_session" not in tools_tasks.create_task(name="by-the-lead", task_type="non-coding")
