from __future__ import annotations

from datetime import date
import re
from typing import Any, Callable

from app.policy import (
    Caller,
    ToolError,
    VALID_SESSION_FILTERS,
    can_view_faq_audience,
    get_authorized_student_ids,
    resolve_student_arg,
    serialize_faq,
    serialize_progress_entry,
    serialize_session,
    serialize_student,
    validate_reschedule,
)
from app.store import DataStore, parse_datetime

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "can", "could", "will", "would", "should", "may",
    "what", "when", "where", "who", "whom", "which", "how", "why",
    "i", "me", "my", "mine", "we", "our", "you", "your", "they", "their", "it", "its",
    "to", "of", "in", "on", "at", "by", "for", "from", "with", "about", "if",
    "and", "or", "but", "as", "into", "up", "there", "here", "this", "that",
    "get", "got", "has", "have", "had", "any", "some", "many", "much",
    "time", "times", "next", "tell", "give", "please", "want", "need", "know",
    "allowed", "possible", "happen", "happens", "student", "students",
})

_NORMALIZE_WORD = {
    "program": "programme",
    "programs": "programme",
    "programmes": "programme",
    "installment": "instalment",
    "installments": "instalment",
    "instalments": "instalment",
    "rescheduling": "reschedule",
    "rescheduled": "reschedule",
    "reschedules": "reschedule",
    "move": "reschedule",
    "postpone": "reschedule",
    "refunds": "refund",
    "refunded": "refund",
    "money": "refund",
    "sessions": "session",
    "class": "session",
    "classes": "session",
    "workshops": "workshop",
    "reports": "report",
    "parents": "parent",
    "coaches": "coach",
    "mentors": "mentor",
    "switch": "change",
    "replace": "change",
    "payments": "payment",
    "pay": "payment",
    "methods": "method",
    "accepted": "accept",
    "fees": "fee",
    "cost": "fee",
    "price": "fee",
    "discounts": "discount",
    "certificates": "certificate",
    "universities": "university",
    "college": "university",
    "applications": "application",
    "hours": "hour",
    "duration": "long",
    "length": "long",
    "holiday": "break",
    "holidays": "break",
    "vacation": "break",
    "paused": "pause",
    "freeze": "pause",
    "hold": "pause",
    "missed": "miss",
    "misses": "miss",
    "skip": "miss",
    "absent": "miss",
    "tracked": "track",
    "escalate": "escalation",
    "escalations": "escalation",
    "renew": "renewal",
    "protected": "protect",
    "protection": "protect",
    "private": "privacy",
    "safe": "protect",
    "secure": "protect",
}

_PENDING_PHRASES = (
    "still pending",
    "pending",
    "not submitted",
    "not done",
    "not completed",
    "incomplete",
    "still working",
    "blocked",
    "delayed",
    "not started",
)


def _tokenize_faq(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        if raw in _STOPWORDS:
            continue
        norm = _NORMALIZE_WORD.get(raw, raw)
        if norm in _STOPWORDS:
            continue
        if len(norm) > 4 and norm.endswith("s") and norm not in {"class", "hours", "across"}:
            norm = _NORMALIZE_WORD.get(norm[:-1], norm[:-1])
        tokens.append(norm)
    return tokens


def _parse_iso_date_strict(raw: Any, field_name: str) -> date:
    if not isinstance(raw, str) or not _ISO_DATE_RE.match(raw.strip()):
        raise ToolError(
            "invalid_request",
            f"'{field_name}' must be a valid ISO date string in YYYY-MM-DD format.",
        )
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise ToolError("invalid_request", f"Invalid '{field_name}' date: {raw!r}.") from exc


def _require_non_empty_text(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError("invalid_request", f"'{field_name}' must be a non-empty string.")
    return raw.strip()


def list_students(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    name_filter = args.get("name")
    needle: str | None = None
    if name_filter is not None:
        if not isinstance(name_filter, str):
            raise ToolError("invalid_request", "'name' must be a string.")
        cleaned = " ".join(name_filter.lower().split())
        if cleaned:
            needle = cleaned

    students: list[dict[str, Any]] = []
    for sid in get_authorized_student_ids(store, caller):
        student = store.get_student(sid)
        if not student:
            continue
        if needle is not None and needle not in student["name"].lower():
            continue
        students.append(serialize_student(student))

    return {"students": students}


def get_roadmap(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    student = resolve_student_arg(store, caller, args.get("student_id"))
    sid = student["student_id"]

    roadmap = store.get_roadmap(sid)
    if roadmap is None:
        raise ToolError(
            "not_found",
            f"No roadmap has been created yet for student '{sid}' ({student['name']}).",
        )

    updated_at = roadmap["updated_at"]
    today_iso = store.now.date().isoformat()
    logs = store.get_progress_for_student(sid)

    conflicts: list[dict[str, Any]] = []
    warnings: list[str] = []

    for goal in roadmap.get("goals", []):
        for milestone in goal.get("milestones", []):
            title_lower = milestone["title"].strip().lower()
            status = str(milestone["status"]).strip().lower()
            due_date = str(milestone["due_date"]).strip()

            if status == "done":
                for entry in logs:
                    if entry["date"] <= updated_at:
                        continue
                    text_lower = entry["text"].lower()
                    if title_lower and title_lower in text_lower and any(p in text_lower for p in _PENDING_PHRASES):
                        conflicts.append({
                            "milestone_id": milestone["milestone_id"],
                            "milestone_title": milestone["title"],
                            "roadmap_status": milestone["status"],
                            "roadmap_updated_at": updated_at,
                            "log_id": entry["log_id"],
                            "log_date": entry["date"],
                            "log_text": entry["text"],
                            "note": (
                                "A progress log dated after the roadmap's updated_at contradicts the "
                                "'done' status. Verify with the coach before telling the family this milestone is complete."
                            ),
                        })
            elif due_date < today_iso:
                warnings.append(
                    f"Milestone {milestone['milestone_id']} ('{milestone['title']}') is past its due date ({due_date}) with status '{milestone['status']}'."
                )

    result: dict[str, Any] = {
        "student_id": roadmap["student_id"],
        "updated_at": updated_at,
        "goals": roadmap["goals"],
    }
    if conflicts:
        result["conflicts"] = conflicts
    if warnings:
        result["warnings"] = warnings
    return result


def list_sessions(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    student = resolve_student_arg(store, caller, args.get("student_id"))
    sid = student["student_id"]

    status_raw = args.get("status")
    status_filter: str | None = None
    if status_raw is not None:
        if not isinstance(status_raw, str) or status_raw.strip().lower() not in VALID_SESSION_FILTERS:
            raise ToolError(
                "invalid_request",
                "'status' must be 'upcoming', 'past', or omitted.",
            )
        status_filter = status_raw.strip().lower()

    now = store.now
    matched: list[tuple[Any, str, dict[str, Any]]] = []
    for session in store.list_sessions_for_student(sid):
        start_dt = parse_datetime(session["start"], store.tz)
        if status_filter == "upcoming":
            # Classify by timestamp vs meta.json "now", and exclude cancelled future sessions.
            if start_dt <= now or session["status"] == "cancelled":
                continue
        elif status_filter == "past":
            if start_dt > now:
                continue
        matched.append((start_dt, session["session_id"], session))

    matched.sort(key=lambda item: (item[0], item[1]))
    serialized = [
        serialize_session(s, caller, now, store.tz)
        for _, _, s in matched
    ]
    return {"sessions": serialized}


def get_progress(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    student = resolve_student_arg(store, caller, args.get("student_id"))
    sid = student["student_id"]

    from_date = _parse_iso_date_strict(args["from"], "from") if args.get("from") is not None else None
    to_date = _parse_iso_date_strict(args["to"], "to") if args.get("to") is not None else None

    if from_date and to_date and from_date > to_date:
        raise ToolError(
            "invalid_request",
            f"'from' ({from_date.isoformat()}) must be on or before 'to' ({to_date.isoformat()}).",
        )

    entries: list[dict[str, Any]] = []
    for entry in store.get_progress_for_student(sid):
        entry_date = date.fromisoformat(entry["date"])
        if from_date and entry_date < from_date:
            continue
        if to_date and entry_date > to_date:
            continue
        entries.append(serialize_progress_entry(entry))

    return {"entries": entries}


def search_faqs(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    query = _require_non_empty_text(args.get("query"), "query")
    query_lower = " ".join(query.lower().split()).rstrip("?.!")
    query_tokens = set(_tokenize_faq(query))
    if not query_tokens:
        exact_only = [
            serialize_faq(f)
            for f in store.get_active_faqs()
            if can_view_faq_audience(caller, f["audience"])
            and query_lower == " ".join(f["question"].lower().split()).rstrip("?.!")
        ]
        return {"results": exact_only}

    scored: list[tuple[float, str, dict[str, Any]]] = []
    for faq in store.get_active_faqs():
        if not can_view_faq_audience(caller, faq["audience"]):
            continue

        q_clean = " ".join(faq["question"].lower().split()).rstrip("?.!")
        q_tokens = set(_tokenize_faq(faq["question"]))
        a_tokens = set(_tokenize_faq(faq["answer"]))
        c_tokens = set(_tokenize_faq(faq.get("category", "")))
        all_tokens = q_tokens | a_tokens | c_tokens

        matched_all = query_tokens & all_tokens
        if not matched_all:
            continue

        coverage = len(matched_all) / len(query_tokens)
        q_matched = query_tokens & q_tokens
        a_only = (query_tokens & a_tokens) - q_tokens
        q_precision = len(q_matched) / len(q_tokens) if q_tokens else 0.0
        is_exact_question = query_lower == q_clean
        is_substring_question = len(query_lower) >= 6 and (query_lower in q_clean or q_clean in query_lower)

        # Avoid weak nearest-guess answers (e.g. returning sibling discount for "retention discount").
        if not is_exact_question and not is_substring_question:
            if len(query_tokens) == 1:
                if len(matched_all) < 1:
                    continue
            elif coverage < 0.6 and len(q_matched) < 2:
                continue

        score = (
            (10.0 if is_exact_question else 0.0)
            + (5.0 if is_substring_question else 0.0)
            + len(q_matched) * 3.0
            + q_precision * 1.5
            + len(query_tokens & c_tokens) * 1.5
            + len(a_only) * 1.0
            + coverage * 2.0
        )
        scored.append((score, faq["faq_id"], faq))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return {"results": [serialize_faq(f) for _, _, f in scored]}


def reschedule_session(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    session, student, old_start, new_dt = validate_reschedule(
        store,
        caller,
        args.get("session_id"),
        args.get("new_datetime"),
    )

    updated = store.update_session_start(session["session_id"], new_dt.isoformat())
    store.append_action(
        action="reschedule_session",
        caller_id=caller.caller_id,
        role=caller.role,
        payload={
            "session_id": updated["session_id"],
            "student_id": student["student_id"],
            "old_start": old_start.isoformat(),
            "new_start": new_dt.isoformat(),
            "policy_applied": "F017",
        },
    )

    # Return exact sample_calls.json shape without leaking internal_note on teen/parent calls.
    return {
        "session": serialize_session(updated, caller, store.now, store.tz, include_warnings=False)
    }


def escalate_to_coach(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    student = resolve_student_arg(store, caller, args.get("student_id"))
    reason = _require_non_empty_text(args.get("reason"), "reason")
    summary = _require_non_empty_text(args.get("summary"), "summary")

    # Always derive coach_id from the student record; never trust a caller-supplied coach_id.
    coach_id = student["coach_id"]
    task_id = store.next_task_id()

    store.append_action(
        action="escalate_to_coach",
        caller_id=caller.caller_id,
        role=caller.role,
        payload={
            "task_id": task_id,
            "student_id": student["student_id"],
            "coach_id": coach_id,
            "reason": reason,
            "summary": summary,
        },
    )

    return {
        "task": {
            "task_id": task_id,
            "student_id": student["student_id"],
            "coach_id": coach_id,
            "reason": reason,
        }
    }


def log_feedback(store: DataStore, caller: Caller, args: dict[str, Any]) -> dict[str, Any]:
    student = resolve_student_arg(store, caller, args.get("student_id"))
    text = _require_non_empty_text(args.get("text"), "text")
    feedback_id = store.next_feedback_id()

    store.append_action(
        action="log_feedback",
        caller_id=caller.caller_id,
        role=caller.role,
        payload={
            "feedback_id": feedback_id,
            "student_id": student["student_id"],
            "text": text,
        },
    )

    return {
        "feedback": {
            "feedback_id": feedback_id,
            "student_id": student["student_id"],
        }
    }


ToolHandler = Callable[[DataStore, Caller, dict[str, Any]], dict[str, Any]]

TOOL_HANDLERS: dict[str, ToolHandler] = {
    "list_students": list_students,
    "get_roadmap": get_roadmap,
    "list_sessions": list_sessions,
    "get_progress": get_progress,
    "search_faqs": search_faqs,
    "reschedule_session": reschedule_session,
    "escalate_to_coach": escalate_to_coach,
    "log_feedback": log_feedback,
}
