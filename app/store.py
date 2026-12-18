from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import json
from pathlib import Path
import re
import threading
from typing import Any
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_ACTIONS_LOG = BASE_DIR / "actions_log.jsonl"

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DMY_DATE_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")


def normalize_id(raw: Any) -> str:
    return str(raw).strip().upper()


def normalize_name(raw: str) -> str:
    cleaned = " ".join(raw.split())
    # Fix all-lowercase entries like " aarav khanna" without altering mixed case like "Kiara D'Souza".
    if cleaned == cleaned.lower():
        return cleaned.title()
    return cleaned


def clean_optional_text(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    return text if text else None


def parse_progress_date(raw: str) -> date:
    text = raw.strip()
    if _ISO_DATE_RE.match(text):
        return date.fromisoformat(text)
    if _DMY_DATE_RE.match(text):
        return datetime.strptime(text, "%d/%m/%Y").date()
    raise ValueError(f"Unsupported date format: {raw!r}. Use YYYY-MM-DD.")


def parse_datetime(raw: str, tz: ZoneInfo, *, allow_naive: bool = False) -> datetime:
    text = raw.strip()
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        if not allow_naive:
            raise ValueError(
                f"Datetime {raw!r} is missing a timezone offset (for example '+05:30')."
            )
        dt = dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _question_key(question: str) -> str:
    return " ".join(question.strip().lower().split())


class DataStore:
    """Thread-safe in-memory store backed by read-only JSON files and actions_log.jsonl."""

    def __init__(
        self,
        data_dir: Path = DEFAULT_DATA_DIR,
        actions_log_path: Path = DEFAULT_ACTIONS_LOG,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.actions_log_path = Path(actions_log_path)
        self._lock = threading.RLock()

        self.now: datetime
        self.timezone_name: str
        self.tz: ZoneInfo

        self.students_by_id: dict[str, dict[str, Any]] = {}
        self.parents_by_id: dict[str, dict[str, Any]] = {}
        self.coaches_by_id: dict[str, dict[str, Any]] = {}
        self.roadmaps_by_student: dict[str, dict[str, Any]] = {}
        self.sessions_by_id: dict[str, dict[str, Any]] = {}
        self.progress_by_student: dict[str, list[dict[str, Any]]] = {}
        self.faqs: list[dict[str, Any]] = []
        self.superseded_faqs: list[dict[str, Any]] = []

        self.action_log: list[dict[str, Any]] = []
        self._task_seq = 0
        self._feedback_seq = 0

        self._load_data()

    def _read_json(self, filename: str) -> Any:
        path = self.data_dir / filename
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def _load_data(self) -> None:
        meta = self._read_json("meta.json")
        self.timezone_name = str(meta["timezone"])
        self.tz = ZoneInfo(self.timezone_name)
        self.now = parse_datetime(meta["now"], self.tz)

        # Students
        students: dict[str, dict[str, Any]] = {}
        for row in self._read_json("students.json"):
            sid = normalize_id(row["student_id"])
            if sid in students:
                continue
            students[sid] = {
                "student_id": sid,
                "name": normalize_name(row["name"]),
                "grade": int(row["grade"]),
                "coach_id": normalize_id(row["coach_id"]),
                "parent_ids": [normalize_id(pid) for pid in row.get("parent_ids", [])],
                "status": str(row["status"]).strip().lower(),
                "joined_on": str(row["joined_on"]).strip(),
                "phone": str(row.get("phone", "")).strip(),
            }
        self.students_by_id = students

        # Parents
        parents: dict[str, dict[str, Any]] = {}
        for row in self._read_json("parents.json"):
            pid = normalize_id(row["parent_id"])
            if pid in parents:
                continue
            parents[pid] = {
                "parent_id": pid,
                "name": normalize_name(row["name"]),
                "student_ids": [normalize_id(sid) for sid in row.get("student_ids", [])],
                "phone": str(row.get("phone", "")).strip(),
                "email": str(row.get("email", "")).strip(),
            }
        self.parents_by_id = parents

        # Coaches
        coaches: dict[str, dict[str, Any]] = {}
        for row in self._read_json("coaches.json"):
            cid = normalize_id(row["coach_id"])
            if cid in coaches:
                continue
            coaches[cid] = {
                "coach_id": cid,
                "name": normalize_name(row["name"]),
                "email": str(row.get("email", "")).strip(),
                "student_ids": [normalize_id(sid) for sid in row.get("student_ids", [])],
            }
        self.coaches_by_id = coaches

        # Roadmaps
        roadmaps: dict[str, dict[str, Any]] = {}
        for row in self._read_json("roadmaps.json"):
            sid = normalize_id(row["student_id"])
            if sid in roadmaps:
                continue
            cleaned = deepcopy(row)
            cleaned["student_id"] = sid
            roadmaps[sid] = cleaned
        self.roadmaps_by_student = roadmaps

        # Sessions (deduplicated by session_id, timestamps normalized to IST)
        sessions: dict[str, dict[str, Any]] = {}
        for row in self._read_json("sessions.json"):
            session_id = normalize_id(row["session_id"])
            if session_id in sessions:
                continue
            start_dt = parse_datetime(row["start"], self.tz, allow_naive=True)
            sessions[session_id] = {
                "session_id": session_id,
                "student_id": normalize_id(row["student_id"]),
                "mentor_id": normalize_id(row["mentor_id"]),
                "mentor_name": str(row["mentor_name"]).strip(),
                "type": str(row["type"]).strip(),
                "start": start_dt.isoformat(),
                "duration_min": int(row["duration_min"]),
                "status": str(row["status"]).strip().lower(),
                "internal_note": clean_optional_text(row.get("internal_note")),
                "summary_for_family": clean_optional_text(row.get("summary_for_family")),
            }
        self.sessions_by_id = sessions

        # Progress logs (normalized IDs and ISO dates, deduplicated, sorted ascending)
        seen_logs: set[str] = set()
        progress: dict[str, list[dict[str, Any]]] = {}
        for row in self._read_json("progress_logs.json"):
            log_id = normalize_id(row["log_id"])
            if log_id in seen_logs:
                continue
            seen_logs.add(log_id)
            sid = normalize_id(row["student_id"])
            iso_date = parse_progress_date(row["date"]).isoformat()
            entry = {
                "log_id": log_id,
                "student_id": sid,
                "date": iso_date,
                "text": str(row["text"]).strip(),
                "logged_by": normalize_id(row["logged_by"]),
            }
            progress.setdefault(sid, []).append(entry)
        for entries in progress.values():
            entries.sort(key=lambda e: (e["date"], e["log_id"]))
        self.progress_by_student = progress

        # FAQs (keep newest updated_at per (audience, normalized question))
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in self._read_json("faqs.json"):
            faq = {
                "faq_id": normalize_id(row["faq_id"]),
                "question": str(row["question"]).strip(),
                "answer": str(row["answer"]).strip(),
                "category": str(row.get("category", "")).strip().lower(),
                "updated_at": str(row["updated_at"]).strip(),
                "audience": str(row.get("audience", "all")).strip().lower(),
            }
            key = (faq["audience"], _question_key(faq["question"]))
            grouped.setdefault(key, []).append(faq)

        active: list[dict[str, Any]] = []
        superseded: list[dict[str, Any]] = []
        for items in grouped.values():
            items.sort(
                key=lambda f: (date.fromisoformat(f["updated_at"]), f["faq_id"]),
                reverse=True,
            )
            winner = items[0]
            active.append(winner)
            for older in items[1:]:
                older_copy = dict(older)
                older_copy["superseded_by"] = winner["faq_id"]
                superseded.append(older_copy)

        active.sort(key=lambda f: f["faq_id"])
        superseded.sort(key=lambda f: f["faq_id"])
        self.faqs = active
        self.superseded_faqs = superseded

    def reset(self) -> None:
        with self._lock:
            self._load_data()
            self.action_log = []
            self._task_seq = 0
            self._feedback_seq = 0
            self.actions_log_path.parent.mkdir(parents=True, exist_ok=True)
            self.actions_log_path.write_text("", encoding="utf-8")

    def list_all_students(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(list(self.students_by_id.values()))

    def get_student(self, student_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.students_by_id.get(normalize_id(student_id))
            return deepcopy(row) if row else None

    def get_parent(self, parent_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.parents_by_id.get(normalize_id(parent_id))
            return deepcopy(row) if row else None

    def get_coach(self, coach_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.coaches_by_id.get(normalize_id(coach_id))
            return deepcopy(row) if row else None

    def get_roadmap(self, student_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.roadmaps_by_student.get(normalize_id(student_id))
            return deepcopy(row) if row else None

    def list_all_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(list(self.sessions_by_id.values()))

    def list_sessions_for_student(self, student_id: str) -> list[dict[str, Any]]:
        sid = normalize_id(student_id)
        with self._lock:
            rows = [s for s in self.sessions_by_id.values() if s["student_id"] == sid]
            return deepcopy(rows)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.sessions_by_id.get(normalize_id(session_id))
            return deepcopy(row) if row else None

    def update_session_start(self, session_id: str, new_start_iso: str) -> dict[str, Any]:
        sid = normalize_id(session_id)
        with self._lock:
            row = self.sessions_by_id[sid]
            row["start"] = new_start_iso
            return deepcopy(row)

    def get_progress_for_student(self, student_id: str) -> list[dict[str, Any]]:
        sid = normalize_id(student_id)
        with self._lock:
            return deepcopy(self.progress_by_student.get(sid, []))

    def get_active_faqs(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.faqs)

    def get_action_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.action_log)

    def next_task_id(self) -> str:
        with self._lock:
            self._task_seq += 1
            return f"T-{self._task_seq:04d}"

    def next_feedback_id(self) -> str:
        with self._lock:
            self._feedback_seq += 1
            return f"FB-{self._feedback_seq:04d}"

    def append_action(
        self,
        action: str,
        caller_id: str,
        role: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            record = {
                "timestamp": self.now.isoformat(),
                "action": action,
                "caller_id": normalize_id(caller_id),
                "role": role,
                **payload,
            }
            self.actions_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.actions_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            self.action_log.append(record)
            return deepcopy(record)


store = DataStore()