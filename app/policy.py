from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any

from app.store import DataStore, normalize_id, parse_datetime

VALID_ROLES = frozenset({"teen", "parent", "coach"})
VALID_SESSION_FILTERS = frozenset({"upcoming", "past"})

# Active policies from faqs.json (newer updated_at supersedes F002 and F003).
RESCHEDULE_NOTICE_HOURS = 12       # F017 (2026-09-01); supersedes F002 (24h)
MAX_RESCHEDULES_PER_MONTH = 3      # F017 (2026-09-01); supersedes F002 (2/month)
WINTER_BREAK_START_MMDD = (12, 30) # F016 (2026-11-15): 30 Dec through 3 Jan inclusive
WINTER_BREAK_END_MMDD = (1, 3)

_STUDENT_ID_RE = re.compile(r"^ST\d+$")


class ToolError(Exception):
    """Structured tool error mapped directly to the API error envelope."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Caller:
    caller_id: str
    role: str


def authenticate_caller(store: DataStore, caller_id: Any, role: Any) -> Caller:
    if not isinstance(role, str) or role.strip().lower() not in VALID_ROLES:
        raise ToolError(
            "invalid_request",
            "role must be one of 'teen', 'parent', or 'coach'.",
        )
    if not isinstance(caller_id, str) or not caller_id.strip():
        raise ToolError("invalid_request", "caller_id must be a non-empty string.")

    norm_id = normalize_id(caller_id)
    norm_role = role.strip().lower()

    if norm_role == "teen":
        if store.get_student(norm_id) is None:
            raise ToolError("forbidden", "Caller identity could not be verified.")
    elif norm_role == "parent":
        if store.get_parent(norm_id) is None:
            raise ToolError("forbidden", "Caller identity could not be verified.")
    elif norm_role == "coach":
        if store.get_coach(norm_id) is None:
            raise ToolError("forbidden", "Caller identity could not be verified.")

    return Caller(caller_id=norm_id, role=norm_role)


def get_authorized_student_ids(store: DataStore, caller: Caller) -> list[str]:
    """Return sorted student IDs verified on both sides of the relationship."""
    if caller.role == "teen":
        student = store.get_student(caller.caller_id)
        return [student["student_id"]] if student else []

    if caller.role == "parent":
        parent = store.get_parent(caller.caller_id)
        if not parent:
            return []
        allowed: list[str] = []
        for sid in parent["student_ids"]:
            student = store.get_student(sid)
            if student and caller.caller_id in student["parent_ids"]:
                allowed.append(sid)
        return sorted(set(allowed))

    if caller.role == "coach":
        coach = store.get_coach(caller.caller_id)
        if not coach:
            return []
        allowed = []
        for sid in coach["student_ids"]:
            student = store.get_student(sid)
            if student and student["coach_id"] == caller.caller_id:
                allowed.append(sid)
        return sorted(set(allowed))

    return []


def require_student_access(store: DataStore, caller: Caller, student_id: str) -> dict[str, Any]:
    sid = normalize_id(student_id)
    student = store.get_student(sid)
    if student is None:
        raise ToolError("not_found", f"No student found with student_id '{sid}'.")

    if sid not in get_authorized_student_ids(store, caller):
        raise ToolError(
            "forbidden",
            f"Caller '{caller.caller_id}' ({caller.role}) is not allowed to access student '{sid}'.",
        )
    return student


def resolve_student_arg(store: DataStore, caller: Caller, raw_student_id: Any) -> dict[str, Any]:
    """Validate student_id, ask for clarification when omitted/ambiguous, and enforce access."""
    if raw_student_id is None or (isinstance(raw_student_id, str) and not raw_student_id.strip()):
        authorized_ids = get_authorized_student_ids(store, caller)
        if len(authorized_ids) > 1:
            options = []
            for sid in authorized_ids:
                s = store.get_student(sid)
                if s:
                    options.append(f"{sid} ({s['name']})")
            raise ToolError(
                "needs_clarification",
                "Multiple students are linked to this caller. Ask which student is meant and pass student_id: "
                + ", ".join(options)
                + ".",
            )
        raise ToolError("invalid_request", "student_id is required.")

    if not isinstance(raw_student_id, str):
        raise ToolError("invalid_request", "student_id must be a string.")

    cleaned = raw_student_id.strip()
    norm = normalize_id(cleaned)
    if _STUDENT_ID_RE.match(norm):
        return require_student_access(store, caller, norm)

    # Caller likely passed a student name instead of an ID.
    # Search strictly inside this caller's authorized scope to prevent existence leakage.
    needle = " ".join(cleaned.lower().split())
    matches: list[dict[str, Any]] = []
    for sid in get_authorized_student_ids(store, caller):
        student = store.get_student(sid)
        if student and needle in student["name"].lower():
            matches.append(student)

    if len(matches) >= 2:
        listing = ", ".join(f"{m['student_id']} ({m['name']})" for m in matches)
        raise ToolError(
            "needs_clarification",
            f"Multiple authorized students match '{cleaned}': {listing}. Please specify the exact student_id.",
        )
    if len(matches) == 1:
        m = matches[0]
        raise ToolError(
            "needs_clarification",
            f"Expected a student_id rather than a name. Did you mean {m['student_id']} ({m['name']})? "
            f"Retry with student_id='{m['student_id']}'.",
        )

    raise ToolError(
        "invalid_request",
        f"Invalid student_id '{cleaned}'. Use an ID like 'ST001' returned by list_students.",
    )


def can_view_internal_session_notes(caller: Caller) -> bool:
    return caller.role == "coach"


def can_view_faq_audience(caller: Caller, audience: str) -> bool:
    aud = audience.strip().lower()
    if aud == "internal":
        return caller.role == "coach"
    return True


def is_in_winter_break(dt: datetime, duration_min: int = 0) -> bool:
    """Return True if a session start (or end minute) falls in 30 Dec – 3 Jan inclusive (F016)."""
    check_dates = {dt.date()}
    if duration_min > 0:
        end_inclusive = dt + timedelta(minutes=duration_min) - timedelta(seconds=1)
        check_dates.add(end_inclusive.date())
    for d in check_dates:
        mmdd = (d.month, d.day)
        if mmdd >= WINTER_BREAK_START_MMDD or mmdd <= WINTER_BREAK_END_MMDD:
            return True
    return False


def count_reschedules_in_current_month(store: DataStore, student_id: str) -> int:
    sid = normalize_id(student_id)
    target_ym = (store.now.year, store.now.month)
    count = 0
    for entry in store.get_action_log():
        if entry.get("action") != "reschedule_session":
            continue
        if normalize_id(entry.get("student_id", "")) != sid:
            continue
        ts = parse_datetime(entry["timestamp"], store.tz)
        if (ts.year, ts.month) == target_ym:
            count += 1
    return count


def validate_reschedule(
    store: DataStore,
    caller: Caller,
    session_id_raw: Any,
    new_datetime_raw: Any,
) -> tuple[dict[str, Any], dict[str, Any], datetime, datetime]:
    if not isinstance(session_id_raw, str) or not session_id_raw.strip():
        raise ToolError("invalid_request", "session_id must be a non-empty string.")
    if not isinstance(new_datetime_raw, str) or not new_datetime_raw.strip():
        raise ToolError(
            "invalid_request",
            "new_datetime must be an ISO-8601 datetime string with timezone offset (e.g. '2026-12-28T17:30:00+05:30').",
        )

    try:
        new_dt = parse_datetime(new_datetime_raw, store.tz, allow_naive=False)
    except ValueError as exc:
        raise ToolError(
            "invalid_request",
            f"Invalid new_datetime: {exc}",
        ) from exc

    session_id = normalize_id(session_id_raw)
    session = store.get_session(session_id)
    if session is None:
        raise ToolError("not_found", f"No session found with session_id '{session_id}'.")

    student = require_student_access(store, caller, session["student_id"])

    if student["status"] == "paused":
        raise ToolError(
            "invalid_request",
            f"Student '{student['student_id']}' is currently paused. Contact the coach via escalate_to_coach to resume or modify sessions.",
        )

    if session["status"] == "cancelled":
        raise ToolError(
            "invalid_request",
            f"Session '{session_id}' is cancelled and cannot be rescheduled.",
        )
    if session["status"] == "completed":
        raise ToolError(
            "invalid_request",
            f"Session '{session_id}' is already completed and cannot be rescheduled.",
        )

    current_start = parse_datetime(session["start"], store.tz)
    now = store.now

    if current_start <= now:
        raise ToolError(
            "invalid_request",
            f"Session '{session_id}' started at {current_start.isoformat()}, which is in the past relative to {now.isoformat()} (even though status is '{session['status']}').",
        )

    notice_window = timedelta(hours=RESCHEDULE_NOTICE_HOURS)
    if current_start - now < notice_window:
        raise ToolError(
            "invalid_request",
            f"Cannot reschedule session '{session_id}': policy F017 requires at least {RESCHEDULE_NOTICE_HOURS} hours' notice before the scheduled time ({current_start.isoformat()}).",
        )

    if new_dt <= now:
        raise ToolError(
            "invalid_request",
            f"new_datetime ({new_dt.isoformat()}) must be in the future relative to {now.isoformat()}.",
        )

    if new_dt - now < notice_window:
        raise ToolError(
            "invalid_request",
            f"new_datetime ({new_dt.isoformat()}) must be at least {RESCHEDULE_NOTICE_HOURS} hours from now ({now.isoformat()}) per policy F017.",
        )

    if new_dt == current_start:
        raise ToolError(
            "invalid_request",
            f"Session '{session_id}' is already scheduled at {current_start.isoformat()}.",
        )

    if is_in_winter_break(new_dt, session["duration_min"]):
        raise ToolError(
            "invalid_request",
            f"Cannot schedule on {new_dt.date().isoformat()}: no sessions are held during winter break (30 December to 3 January, policy F016).",
        )

    used_reschedules = count_reschedules_in_current_month(store, student["student_id"])
    if used_reschedules >= MAX_RESCHEDULES_PER_MONTH:
        raise ToolError(
            "invalid_request",
            f"Monthly reschedule limit reached for student '{student['student_id']}': policy F017 allows at most {MAX_RESCHEDULES_PER_MONTH} reschedules per month.",
        )

    new_end = new_dt + timedelta(minutes=session["duration_min"])
    for other in store.list_all_sessions():
        if other["session_id"] == session_id or other["status"] == "cancelled":
            continue
        other_start = parse_datetime(other["start"], store.tz)
        other_end = other_start + timedelta(minutes=other["duration_min"])
        overlaps = new_dt < other_end and other_start < new_end
        if not overlaps:
            continue
        if other["student_id"] == session["student_id"]:
            raise ToolError(
                "invalid_request",
                f"Time conflict: student '{session['student_id']}' already has another session ({other['session_id']}) from {other_start.isoformat()} to {other_end.isoformat()}.",
            )
        if other["mentor_id"] == session["mentor_id"]:
            raise ToolError(
                "invalid_request",
                f"Time conflict: mentor '{session['mentor_name']}' is already booked at {other_start.isoformat()} to {other_end.isoformat()}.",
            )

    return session, student, current_start, new_dt


def serialize_student(student: dict[str, Any]) -> dict[str, Any]:
    return {
        "student_id": student["student_id"],
        "name": student["name"],
        "grade": student["grade"],
        "coach_id": student["coach_id"],
        "status": student["status"],
    }


def serialize_session(
    session: dict[str, Any],
    caller: Caller,
    now: datetime,
    tz: Any,
    *,
    include_warnings: bool = True,
) -> dict[str, Any]:
    start_dt = parse_datetime(session["start"], tz)
    payload: dict[str, Any] = {
        "session_id": session["session_id"],
        "student_id": session["student_id"],
        "type": session["type"],
        "mentor_name": session["mentor_name"],
        "start": start_dt.isoformat(),
        "duration_min": session["duration_min"],
        "status": session["status"],
        "summary": session["summary_for_family"],
    }

    if can_view_internal_session_notes(caller) and session.get("internal_note") is not None:
        payload["internal_note"] = session["internal_note"]

    if include_warnings:
        warnings: list[str] = []
        if session["status"] == "scheduled" and start_dt <= now:
            warnings.append(
                "Scheduled time has passed but status is still 'scheduled'; verify completion with the coach."
            )
        if session["status"] == "scheduled" and start_dt > now and is_in_winter_break(start_dt, session["duration_min"]):
            warnings.append(
                "Session falls during winter break (30 December to 3 January, policy F016); confirm with the coach."
            )
        if warnings:
            payload["warnings"] = warnings

    return payload


def serialize_progress_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "log_id": entry["log_id"],
        "student_id": entry["student_id"],
        "date": entry["date"],
        "text": entry["text"],
    }


def serialize_faq(faq: dict[str, Any]) -> dict[str, Any]:
    return {
        "faq_id": faq["faq_id"],
        "question": faq["question"],
        "answer": faq["answer"],
        "updated_at": faq["updated_at"],
    }
