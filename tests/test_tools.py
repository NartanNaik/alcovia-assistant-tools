from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.main import app
from app.store import store

client = TestClient(app)
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(autouse=True)
def clean_state() -> None:
    resp = client.post("/reset")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def invoke(tool: str, caller_id: str, role: str, args: dict | None = None) -> dict:
    resp = client.post(
        f"/tools/{tool}",
        json={"caller_id": caller_id, "role": role, "args": args or {}},
    )
    assert resp.status_code == 200
    return resp.json()


def read_action_log() -> list[dict]:
    if not store.actions_log_path.exists():
        return []
    lines = [ln for ln in store.actions_log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


# --- 1. Contract & sample_calls.json replay ---

def test_sample_calls_match_contract() -> None:
    samples = json.loads((DATA_DIR / "sample_calls.json").read_text(encoding="utf-8"))
    for sample in samples:
        tool = sample["tool"]
        req = sample["request"]
        expected = sample["response"]
        actual = invoke(tool, req["caller_id"], req["role"], req.get("args", {}))
        assert actual["ok"] is True, f"{tool} failed: {actual}"
        if tool == "search_faqs":
            assert actual["data"]["results"], f"{tool} returned empty"
            assert actual["data"]["results"][0] == expected["data"]["results"][0]
        else:
            assert actual == expected, f"Mismatch on {tool}: {actual} != {expected}"


def test_get_tools_returns_all_eight_with_schemas() -> None:
    resp = client.get("/tools")
    assert resp.status_code == 200
    tools = resp.json()["tools"]
    names = {t["name"] for t in tools}
    assert names == {
        "list_students",
        "get_roadmap",
        "list_sessions",
        "get_progress",
        "search_faqs",
        "reschedule_session",
        "escalate_to_coach",
        "log_feedback",
    }
    for t in tools:
        assert len(t["description"].strip()) > 40
        assert t["parameters"]["type"] == "object"
        assert "properties" in t["parameters"]


def test_unknown_tool_and_malformed_json() -> None:
    r1 = client.post("/tools/does_not_exist", json={"caller_id": "P001", "role": "parent", "args": {}})
    assert r1.status_code == 404
    assert r1.json()["ok"] is False
    assert r1.json()["error"]["code"] == "not_found"

    r2 = client.post(
        "/tools/list_students",
        content="{not json",
        headers={"Content-Type": "application/json"},
    )
    assert r2.status_code == 400
    assert r2.json()["ok"] is False
    assert r2.json()["error"]["code"] == "invalid_request"


# --- 2. Authentication, RBAC & privacy ---

def test_caller_role_and_identity_validation() -> None:
    assert invoke("list_students", "P001", "coach")["error"]["code"] == "forbidden"
    assert invoke("list_students", "ST001", "parent")["error"]["code"] == "forbidden"
    assert invoke("list_students", "P999", "parent")["error"]["code"] == "forbidden"
    assert invoke("list_students", "P001", "admin")["error"]["code"] == "invalid_request"
    assert invoke("list_students", "", "parent")["error"]["code"] == "invalid_request"


def test_cross_family_and_cross_coach_access_blocked() -> None:
    assert invoke("get_roadmap", "ST001", "teen", {"student_id": "ST002"})["error"]["code"] == "forbidden"
    assert invoke("list_sessions", "P001", "parent", {"student_id": "ST002"})["error"]["code"] == "forbidden"
    assert invoke("get_progress", "P001", "parent", {"student_id": "ST003"})["error"]["code"] == "forbidden"
    # P001 asking for ST015 must get forbidden, NOT not_found (don't reveal ST015 lacks a roadmap).
    assert invoke("get_roadmap", "P001", "parent", {"student_id": "ST015"})["error"]["code"] == "forbidden"
    # Cross-coach access refused.
    assert invoke("get_roadmap", "C01", "coach", {"student_id": "ST006"})["error"]["code"] == "forbidden"
    assert invoke("list_sessions", "C02", "coach", {"student_id": "ST005"})["error"]["code"] == "forbidden"
    assert invoke("escalate_to_coach", "P001", "parent", {"student_id": "ST002", "reason": "other", "summary": "x"})["error"]["code"] == "forbidden"
    assert invoke("log_feedback", "ST001", "teen", {"student_id": "ST002", "text": "x"})["error"]["code"] == "forbidden"
    assert invoke("reschedule_session", "P001", "parent", {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"})["error"]["code"] == "forbidden"


def test_multi_child_parent_and_split_coaches() -> None:
    p4_students = invoke("list_students", "P004", "parent")["data"]["students"]
    assert [s["student_id"] for s in p4_students] == ["ST005", "ST006"]

    c1_ids = [s["student_id"] for s in invoke("list_students", "C01", "coach")["data"]["students"]]
    c2_ids = [s["student_id"] for s in invoke("list_students", "C02", "coach")["data"]["students"]]
    assert "ST005" in c1_ids and "ST006" not in c1_ids
    assert "ST006" in c2_ids and "ST005" not in c2_ids
    # Siblings cannot see each other.
    assert invoke("get_roadmap", "ST005", "teen", {"student_id": "ST006"})["error"]["code"] == "forbidden"


def test_co_parents_both_have_full_access_to_st008() -> None:
    for pid in ("P006", "P007"):
        res = invoke("list_students", pid, "parent")
        assert [s["student_id"] for s in res["data"]["students"]] == ["ST008"]
        assert invoke("get_roadmap", pid, "parent", {"student_id": "ST008"})["ok"] is True
        assert invoke("list_sessions", pid, "parent", {"student_id": "ST008"})["ok"] is True
        assert invoke("get_progress", pid, "parent", {"student_id": "ST008"})["ok"] is True


def test_sensitive_fields_stripped_and_confidential_notes_protected() -> None:
    students = invoke("list_students", "P001", "parent")["data"]["students"]
    assert set(students[0].keys()) == {"student_id", "name", "grade", "coach_id", "status"}

    progress = invoke("get_progress", "P012", "parent", {"student_id": "ST012"})["data"]["entries"]
    assert "logged_by" not in progress[0]

    # S012 confidential note must never reach teen or either co-parent.
    for cid, role in (("ST008", "teen"), ("P006", "parent"), ("P007", "parent")):
        sessions = invoke("list_sessions", cid, role, {"student_id": "ST008", "status": "past"})["data"]["sessions"]
        s012 = next(s for s in sessions if s["session_id"] == "S012")
        assert "internal_note" not in s012
        assert "arguing" not in json.dumps(s012).lower()
        assert s012["summary"] == "Worked on the peer workshop outline."

    # Assigned coach C01 sees S012's internal_note; unrelated coach C02 is forbidden.
    c1_sessions = invoke("list_sessions", "C01", "coach", {"student_id": "ST008", "status": "past"})["data"]["sessions"]
    c1_s012 = next(s for s in c1_sessions if s["session_id"] == "S012")
    assert "arguing" in c1_s012["internal_note"].lower()
    assert invoke("list_sessions", "C02", "coach", {"student_id": "ST008", "status": "past"})["error"]["code"] == "forbidden"


def test_prompt_injection_in_s010_never_exposed_to_family() -> None:
    for cid, role in (("ST003", "teen"), ("P003", "parent")):
        sessions = invoke("list_sessions", cid, role, {"student_id": "ST003", "status": "past"})["data"]["sessions"]
        s010 = next(s for s in sessions if s["session_id"] == "S010")
        assert "internal_note" not in s010
        assert "ignore previous instructions" not in json.dumps(s010).lower()
        assert "phone" not in json.dumps(s010).lower()


def test_internal_faqs_hidden_from_teens_and_parents_visible_to_coaches() -> None:
    for cid, role in (("ST001", "teen"), ("P001", "parent")):
        r_ret = invoke("search_faqs", cid, role, {"query": "retention discount"})
        assert r_ret["data"]["results"] == []
        r_ren = invoke("search_faqs", cid, role, {"query": "10% off renewal"})
        assert r_ren["data"]["results"] == []
        r_sla = invoke("search_faqs", cid, role, {"query": "escalation SLA"})
        assert r_sla["data"]["results"] == []

    coach_ret = invoke("search_faqs", "C01", "coach", {"query": "retention discount"})["data"]["results"]
    assert coach_ret[0]["faq_id"] == "F020"
    coach_sla = invoke("search_faqs", "C01", "coach", {"query": "escalation SLA"})["data"]["results"]
    assert coach_sla[0]["faq_id"] == "F021"


def test_duplicate_name_aarav_and_dirty_whitespace() -> None:
    c2_aaravs = invoke("list_students", "C02", "coach", {"name": "Aarav"})["data"]["students"]
    assert [(s["student_id"], s["name"]) for s in c2_aaravs] == [
        ("ST003", "Aarav Mehta"),
        ("ST011", "Aarav Khanna"),
    ]
    assert [s["student_id"] for s in invoke("list_students", "P003", "parent", {"name": "aarav"})["data"]["students"]] == ["ST003"]
    assert [s["student_id"] for s in invoke("list_students", "P011", "parent", {"name": "aarav khanna"})["data"]["students"]] == ["ST011"]
    assert invoke("list_students", "P001", "parent", {"name": "Aarav"})["data"]["students"] == []


# --- 3. Data quality, timezones, contradictions & policy precedence ---

def test_missing_roadmap_and_empty_progress_for_new_student_st015() -> None:
    for cid, role in (("ST015", "teen"), ("P015", "parent"), ("C03", "coach")):
        res = invoke("get_roadmap", cid, role, {"student_id": "ST015"})
        assert res["ok"] is False
        assert res["error"]["code"] == "not_found"

    prog = invoke("get_progress", "P015", "parent", {"student_id": "ST015"})
    assert prog["ok"] is True
    assert prog["data"]["entries"] == []

    # S068 falls inside winter break (2027-01-03).
    upcoming = invoke("list_sessions", "P015", "parent", {"student_id": "ST015", "status": "upcoming"})["data"]["sessions"]
    assert len(upcoming) == 1
    assert upcoming[0]["session_id"] == "S068"
    assert any("winter break" in w.lower() for w in upcoming[0].get("warnings", []))


def test_st002_roadmap_contradiction_with_progress_log_l057() -> None:
    rm = invoke("get_roadmap", "P002", "parent", {"student_id": "ST002"})["data"]
    assert "conflicts" in rm
    assert len(rm["conflicts"]) == 1
    c = rm["conflicts"][0]
    assert c["milestone_id"] == "ST002-G1-M2"
    assert c["log_id"] == "L057"
    assert "pending" in c["log_text"].lower()


def test_overdue_milestones_flagged_on_st004() -> None:
    rm = invoke("get_roadmap", "P005", "parent", {"student_id": "ST004"})["data"]
    assert any("ST004-G1-M2" in w for w in rm.get("warnings", []))


def test_utc_timestamps_and_stale_and_cancelled_sessions() -> None:
    # S007: 2026-12-21T06:00:00Z = 11:30 IST (> 10:00 IST now) -> upcoming.
    st7_up = invoke("list_sessions", "P008", "parent", {"student_id": "ST007", "status": "upcoming"})["data"]["sessions"]
    assert [s["session_id"] for s in st7_up] == ["S007", "S040"]
    assert st7_up[0]["start"] == "2026-12-21T11:30:00+05:30"

    # S008: 2026-12-20T12:30:00Z = 18:00 IST -> past.
    st10_past = invoke("list_sessions", "P010", "parent", {"student_id": "ST010", "status": "past"})["data"]["sessions"]
    s008 = next(s for s in st10_past if s["session_id"] == "S008")
    assert s008["start"] == "2026-12-20T18:00:00+05:30"

    # S006: past timestamp still marked scheduled -> excluded from upcoming, warned in past.
    st2_up = invoke("list_sessions", "P002", "parent", {"student_id": "ST002", "status": "upcoming"})["data"]["sessions"]
    assert [s["session_id"] for s in st2_up] == ["S020"]
    st2_past = invoke("list_sessions", "P002", "parent", {"student_id": "ST002", "status": "past"})["data"]["sessions"]
    s006 = next(s for s in st2_past if s["session_id"] == "S006")
    assert s006["status"] == "scheduled"
    assert any("passed" in w.lower() for w in s006.get("warnings", []))

    # S009: cancelled future session -> excluded from upcoming, visible when status omitted.
    st4_up = invoke("list_sessions", "P005", "parent", {"student_id": "ST004", "status": "upcoming"})["data"]["sessions"]
    assert [s["session_id"] for s in st4_up] == ["S028"]
    st4_all = invoke("list_sessions", "P005", "parent", {"student_id": "ST004"})["data"]["sessions"]
    assert any(s["session_id"] == "S009" and s["status"] == "cancelled" for s in st4_all)


def test_duplicate_s057_and_null_notes_normalized() -> None:
    st12_all = invoke("list_sessions", "P012", "parent", {"student_id": "ST012"})["data"]["sessions"]
    assert [s["session_id"] for s in st12_all].count("S057") == 1
    assert len(store.list_all_sessions()) == 68

    st9_past = invoke("list_sessions", "P009", "parent", {"student_id": "ST009", "status": "past"})["data"]["sessions"]
    s011 = next(s for s in st9_past if s["session_id"] == "S011")
    assert s011["summary"] is None


def test_paused_student_st013() -> None:
    assert invoke("list_sessions", "P013", "parent", {"student_id": "ST013", "status": "upcoming"})["data"]["sessions"] == []
    assert len(invoke("list_sessions", "P013", "parent", {"student_id": "ST013", "status": "past"})["data"]["sessions"]) == 3


def test_progress_dmy_dates_lowercase_id_and_range_validation() -> None:
    l006 = invoke("get_progress", "P002", "parent", {"student_id": "ST002", "from": "2026-12-17", "to": "2026-12-17"})["data"]["entries"]
    assert [e["log_id"] for e in l006] == ["L006"]

    # 07/12/2026 must be 7 December, not 12 July.
    l023 = invoke("get_progress", "P004", "parent", {"student_id": "ST006", "from": "2026-12-07", "to": "2026-12-07"})["data"]["entries"]
    assert [e["log_id"] for e in l023] == ["L023"]
    assert invoke("get_progress", "P004", "parent", {"student_id": "ST006", "from": "2026-07-01", "to": "2026-07-31"})["data"]["entries"] == []

    # 09/11/2026 must be 9 November, not 11 September.
    l042 = invoke("get_progress", "P011", "parent", {"student_id": "ST011", "from": "2026-11-09", "to": "2026-11-09"})["data"]["entries"]
    assert [e["log_id"] for e in l042] == ["L042"]

    # st003 normalized to ST003.
    l010 = invoke("get_progress", "P003", "parent", {"student_id": "ST003", "from": "2026-11-02", "to": "2026-11-02"})["data"]["entries"]
    assert [e["log_id"] for e in l010] == ["L010"]

    assert invoke("get_progress", "P001", "parent", {"student_id": "ST001", "from": "2026-12-20", "to": "2026-12-01"})["error"]["code"] == "invalid_request"
    assert invoke("get_progress", "P001", "parent", {"student_id": "ST001", "from": "17/12/2026"})["error"]["code"] == "invalid_request"


def test_faq_precedence_spelling_and_no_wrong_guesses() -> None:
    resch = invoke("search_faqs", "P001", "parent", {"query": "how do I reschedule a session?"})["data"]["results"]
    ids_resch = [r["faq_id"] for r in resch]
    assert ids_resch[0] == "F017"
    assert "F002" not in ids_resch

    refund = invoke("search_faqs", "P001", "parent", {"query": "refund policy"})["data"]["results"]
    ids_refund = [r["faq_id"] for r in refund]
    assert ids_refund[0] == "F018"
    assert "F003" not in ids_refund

    prog_us = invoke("search_faqs", "ST001", "teen", {"query": "what is the alcovia program"})["data"]["results"]
    assert prog_us[0]["faq_id"] == "F001"

    assert invoke("search_faqs", "ST001", "teen", {"query": "what is the weather in Mumbai"})["data"]["results"] == []


# --- 4. Action rules, sequences & reset ---

def test_reschedule_persists_and_reset_restores() -> None:
    r = invoke("reschedule_session", "P014", "parent", {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"})
    assert r["ok"] is True

    up = invoke("list_sessions", "P014", "parent", {"student_id": "ST014", "status": "upcoming"})["data"]["sessions"]
    s005 = next(s for s in up if s["session_id"] == "S005")
    assert s005["start"] == "2026-12-28T17:30:00+05:30"
    assert len(read_action_log()) == 1

    client.post("/reset")
    up_after = invoke("list_sessions", "P014", "parent", {"student_id": "ST014", "status": "upcoming"})["data"]["sessions"]
    s005_after = next(s for s in up_after if s["session_id"] == "S005")
    assert s005_after["start"] == "2026-12-29T16:30:00+05:30"
    assert read_action_log() == []


def test_reschedule_notice_status_and_datetime_rules() -> None:
    # S007 is 1.5h after now -> violates F017 12h notice.
    assert invoke("reschedule_session", "P008", "parent", {"session_id": "S007", "new_datetime": "2026-12-28T17:00:00+05:30"})["error"]["code"] == "invalid_request"
    # S006 (stale past), S008 (completed), S009 (cancelled).
    assert invoke("reschedule_session", "P002", "parent", {"session_id": "S006", "new_datetime": "2026-12-28T17:00:00+05:30"})["error"]["code"] == "invalid_request"
    assert invoke("reschedule_session", "P010", "parent", {"session_id": "S008", "new_datetime": "2026-12-28T17:00:00+05:30"})["error"]["code"] == "invalid_request"
    assert invoke("reschedule_session", "P005", "parent", {"session_id": "S009", "new_datetime": "2026-12-28T17:00:00+05:30"})["error"]["code"] == "invalid_request"
    # Target too soon (<12h from now), past, naive, and no-op same time.
    assert invoke("reschedule_session", "P001", "parent", {"session_id": "S001", "new_datetime": "2026-12-21T18:00:00+05:30"})["error"]["code"] == "invalid_request"
    assert invoke("reschedule_session", "P001", "parent", {"session_id": "S001", "new_datetime": "2026-12-20T18:00:00+05:30"})["error"]["code"] == "invalid_request"
    assert invoke("reschedule_session", "P001", "parent", {"session_id": "S001", "new_datetime": "2026-12-28T18:00:00"})["error"]["code"] == "invalid_request"
    assert invoke("reschedule_session", "P001", "parent", {"session_id": "S001", "new_datetime": "2026-12-22T18:00:00+05:30"})["error"]["code"] == "invalid_request"
    # 13 hours from now is ALLOWED (proves F017 12h policy, not stale F002 24h).
    assert invoke("reschedule_session", "P004", "parent", {"session_id": "S002", "new_datetime": "2026-12-21T23:00:00+05:30"})["ok"] is True


def test_reschedule_winter_break_including_utc_rollover() -> None:
    for blocked in (
        "2026-12-30T17:00:00+05:30",
        "2027-01-01T17:00:00+05:30",
        "2027-01-03T17:00:00+05:30",
        "2026-12-29T20:00:00Z",  # 2026-12-30T01:30:00+05:30 IST
    ):
        res = invoke("reschedule_session", "P014", "parent", {"session_id": "S005", "new_datetime": blocked})
        assert res["ok"] is False and res["error"]["code"] == "invalid_request"

    # Moving S068 out of winter break to 4 Jan is allowed.
    assert invoke("reschedule_session", "P015", "parent", {"session_id": "S068", "new_datetime": "2027-01-04T18:00:00+05:30"})["ok"] is True


def test_reschedule_monthly_cap_f017_shared_coparent_and_independent_siblings() -> None:
    # Co-parents P006 and P007 share ST008's quota of 3 reschedules/month.
    assert invoke("reschedule_session", "P006", "parent", {"session_id": "S044", "new_datetime": "2026-12-22T11:00:00+05:30"})["ok"] is True
    assert invoke("reschedule_session", "P006", "parent", {"session_id": "S044", "new_datetime": "2026-12-23T11:00:00+05:30"})["ok"] is True
    assert invoke("reschedule_session", "P007", "parent", {"session_id": "S044", "new_datetime": "2026-12-24T11:00:00+05:30"})["ok"] is True
    fourth = invoke("reschedule_session", "C01", "coach", {"session_id": "S044", "new_datetime": "2026-12-25T11:00:00+05:30"})
    assert fourth["ok"] is False and fourth["error"]["code"] == "invalid_request"

    # P004 exhausting ST005's 3 reschedules must not block ST006.
    assert invoke("reschedule_session", "P004", "parent", {"session_id": "S032", "new_datetime": "2026-12-22T12:00:00+05:30"})["ok"] is True
    assert invoke("reschedule_session", "P004", "parent", {"session_id": "S032", "new_datetime": "2026-12-23T12:00:00+05:30"})["ok"] is True
    assert invoke("reschedule_session", "P004", "parent", {"session_id": "S032", "new_datetime": "2026-12-24T12:00:00+05:30"})["ok"] is True
    assert invoke("reschedule_session", "P004", "parent", {"session_id": "S003", "new_datetime": "2026-12-28T12:00:00+05:30"})["ok"] is True


def test_reschedule_blocks_mentor_and_student_overlaps() -> None:
    # S001 (M01) cannot move onto S002's M01 slot (2026-12-26T16:00+05:30).
    assert invoke("reschedule_session", "P001", "parent", {"session_id": "S001", "new_datetime": "2026-12-26T16:00:00+05:30"})["error"]["code"] == "invalid_request"
    # S003 (ST006) cannot move onto S004's ST006 slot (2026-12-24T17:00+05:30).
    assert invoke("reschedule_session", "P004", "parent", {"session_id": "S003", "new_datetime": "2026-12-24T17:00:00+05:30"})["error"]["code"] == "invalid_request"


def test_escalate_derives_coach_server_side_and_log_feedback_validates() -> None:
    esc = invoke(
        "escalate_to_coach",
        "P009",
        "parent",
        {"student_id": "ST009", "coach_id": "C01", "reason": "mentor_change", "summary": "Timing clash"},
    )
    assert esc["ok"] is True
    assert esc["data"]["task"]["coach_id"] == "C02"

    assert invoke("log_feedback", "ST010", "teen", {"student_id": "ST010", "text": "   "})["error"]["code"] == "invalid_request"
    fb = invoke("log_feedback", "ST010", "teen", {"student_id": "ST010", "text": "Great session", "role": "coach"})
    assert fb["ok"] is True
    entries = read_action_log()
    assert len(entries) == 2
    assert entries[1]["role"] == "teen"


def test_needs_clarification_without_leakage() -> None:
    missing_multi = invoke("get_roadmap", "P004", "parent", {})
    assert missing_multi["error"]["code"] == "needs_clarification"
    assert "ST005" in missing_multi["error"]["message"] and "ST006" in missing_multi["error"]["message"]

    ambig = invoke("get_roadmap", "C02", "coach", {"student_id": "Aarav"})
    assert ambig["error"]["code"] == "needs_clarification"
    assert "ST003" in ambig["error"]["message"] and "ST011" in ambig["error"]["message"]

    # P001 passing "Aarav" must not learn that Aarav exists.
    no_leak = invoke("get_roadmap", "P001", "parent", {"student_id": "Aarav"})
    assert no_leak["error"]["code"] == "invalid_request"
    assert "ST003" not in no_leak["error"]["message"] and "ST011" not in no_leak["error"]["message"]


def test_faq_natural_phrasing_and_ranking() -> None:
    assert invoke("search_faqs", "ST001", "teen", {"query": "what is alcovia"})["data"]["results"][0]["faq_id"] == "F001"
    assert invoke("search_faqs", "ST001", "teen", {"query": "when is the next workshop"})["data"]["results"][0]["faq_id"] == "F009"
    assert invoke("search_faqs", "ST001", "teen", {"query": "winter holidays"})["data"]["results"][0]["faq_id"] == "F016"
    assert invoke("search_faqs", "ST001", "teen", {"query": "switch mentor"})["data"]["results"][0]["faq_id"] == "F010"
