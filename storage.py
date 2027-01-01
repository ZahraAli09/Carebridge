"""Case storage: Supabase (STORAGE_BACKEND=supabase) or local JSON files (STORAGE_BACKEND=local).

Supabase layout (create / upgrade with supabase_schema.sql):
  cases           - one row per consultation: status, urgency, AI + doctor decisions, times, full record in `data`
  patient_intake  - one row per consultation: the intake form answers
  messages        - one row per chat message (case_id, seq, role, content), saved after every turn
  doctor_reviews  - one row per reviewed case: reviewer, decision, what was sent, notes

If Supabase is unreachable, records are written to data/cases/ instead so nothing is lost,
and a warning is printed.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import config

_client = None


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------- Supabase ----------
def _use_supabase() -> bool:
    return config.STORAGE_BACKEND == "supabase"


def _sb():
    global _client
    if _client is None:
        if not (config.SUPABASE_URL and config.SUPABASE_KEY):
            raise RuntimeError("STORAGE_BACKEND=supabase but SUPABASE_URL / SUPABASE_KEY are not set")
        from supabase import create_client
        _client = create_client(config.SUPABASE_URL, config.SUPABASE_KEY)
    return _client


LEGACY_CASE_COLUMNS = ("case_id", "status", "review_mode", "chief_complaint", "created_at", "updated_at", "data")
_warned: set[str] = set()


def _as_list(v) -> list[str] | None:
    if v is None or v == "":
        return None
    return [str(x) for x in v] if isinstance(v, list) else [str(v)]


def _age(v) -> int | None:
    m = re.match(r"\s*(\d{1,3})", str(v)) if v is not None else None
    return int(m.group(1)) if m else None


def _urgency(case: dict) -> str | None:
    for path in (("final_view",), ("human_review", "revised_assessment"), ("ai_review", "revised_assessment"),
                 ("draft_assessment",)):
        node = case
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict) and node.get("urgency"):
            return node["urgency"]
    return None


def _row(case: dict) -> dict:
    hr = case.get("human_review") or {}
    total = (case.get("timings") or {}).get("total")
    return {"case_id": case["case_id"], "status": case.get("status"), "review_mode": case.get("review_mode"),
            "chief_complaint": (case.get("profile") or {}).get("chief_complaint"),
            "created_at": case["created_at"], "updated_at": case["updated_at"],
            "urgency": _urgency(case), "ai_decision": (case.get("ai_review") or {}).get("decision"),
            "doctor_decision": hr.get("decision"), "reviewer_name": hr.get("reviewer"), "reviewed_at": hr.get("reviewed_at"),
            "red_flags": "; ".join(f.get("reason", "") for f in case.get("red_flags") or [] if isinstance(f, dict)) or None,
            "total_seconds": total if isinstance(total, (int, float)) else None,
            "data": json.loads(json.dumps(case, ensure_ascii=False, default=str))}


def _intake_row(case: dict) -> dict | None:
    p = case.get("profile") or {}
    if not p.get("chief_complaint"):
        return None
    return {"case_id": case["case_id"], "age": _age(p.get("age")), "sex": p.get("sex"),
            "pregnancy_status": p.get("pregnancy_status"), "chief_complaint": p.get("chief_complaint"),
            "symptoms": _as_list(p.get("symptoms")), "duration": p.get("duration"), "severity": p.get("severity"),
            "conditions": _as_list(p.get("medical_history")), "medications": _as_list(p.get("current_medications")),
            "allergies": _as_list(p.get("allergies")), "updated_at": case["updated_at"]}


def _review_row(case: dict) -> dict | None:
    hr = case.get("human_review") or {}
    if hr.get("decision") not in ("approved", "modified", "rejected") or not hr.get("reviewer"):
        return None
    a = hr.get("revised_assessment") or {}
    ai = case.get("ai_review") or {}
    return {"case_id": case["case_id"], "reviewer_name": hr["reviewer"], "decision": hr["decision"],
            "urgency": a.get("urgency"), "summary": a.get("summary"), "patient_note": hr.get("patient_note"),
            "internal_notes": hr.get("notes"), "assessment": json.loads(json.dumps(a, ensure_ascii=False, default=str)),
            "ai_decision": ai.get("decision"), "ai_safety_issues": ai.get("safety_issues"),
            "reviewed_at": hr.get("reviewed_at") or case["updated_at"]}


def _warn(action: str, e: Exception) -> None:
    print(f"[storage] Supabase {action} failed ({type(e).__name__}: {str(e)[:200]}) - using local files")


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        print(f"[storage] {message}")


# ---------- local files ----------
def _path(case_id: str) -> Path:
    return Path(config.CASES_DIR) / f"{case_id}.json"


def _save_local(case: dict) -> None:
    Path(config.CASES_DIR).mkdir(parents=True, exist_ok=True)
    _path(case["case_id"]).write_text(json.dumps(case, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _load_local(case_id: str) -> dict | None:
    p = _path(case_id)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _list_local() -> list[dict]:
    d = Path(config.CASES_DIR)
    return [json.loads(p.read_text(encoding="utf-8")) for p in d.glob("*.json")] if d.exists() else []


# ---------- public API ----------
def save_case(case: dict) -> None:
    case.setdefault("created_at", now())
    case["updated_at"] = now()
    if _use_supabase():
        try:
            _upsert_case(case)
            _save_details(case)
            return
        except Exception as e:
            _warn("save_case", e)
    _save_local(case)


def _upsert_case(case: dict) -> None:
    row = _row(case)
    try:
        _sb().table(config.SUPABASE_CASES_TABLE).upsert(row).execute()
    except Exception as e:
        if "column" not in str(e).lower():
            raise
        # database not upgraded yet: save with the original columns so nothing is lost
        _warn_once("schema", "Your Supabase tables are the old version. Run supabase_schema.sql in the Supabase "
                             "SQL Editor to add the intake form, doctor review and summary columns.")
        _sb().table(config.SUPABASE_CASES_TABLE).upsert({k: row[k] for k in LEGACY_CASE_COLUMNS}).execute()


def _save_details(case: dict) -> None:
    """Form answers and doctor review in their own tables. Best effort: the full record is already in `cases`."""
    for table, row in (("patient_intake", _intake_row(case)), ("doctor_reviews", _review_row(case))):
        if row is None:
            continue
        try:
            _sb().table(table).upsert(row, on_conflict="case_id").execute()
        except Exception as e:
            _warn_once(table, f"Couldn't save to '{table}' ({type(e).__name__}: {str(e)[:120]}). "
                              "Run supabase_schema.sql in the Supabase SQL Editor.")


def load_case(case_id: str) -> dict | None:
    if _use_supabase():
        try:
            rows = (_sb().table(config.SUPABASE_CASES_TABLE).select("data")
                    .eq("case_id", case_id).limit(1).execute().data)
            if rows:
                return rows[0]["data"]
        except Exception as e:
            _warn("load_case", e)
    return _load_local(case_id)


def list_cases(limit: int = 200) -> list[dict]:
    cases = {c["case_id"]: c for c in _list_local()}  # includes any fallback copies
    if _use_supabase():
        try:
            rows = (_sb().table(config.SUPABASE_CASES_TABLE).select("data")
                    .order("updated_at", desc=True).limit(limit).execute().data)
            for r in rows:
                c = r["data"]
                if c["case_id"] not in cases or c.get("updated_at", "") >= cases[c["case_id"]].get("updated_at", ""):
                    cases[c["case_id"]] = c
        except Exception as e:
            _warn("list_cases", e)
    return sorted(cases.values(), key=lambda c: c.get("updated_at", ""), reverse=True)[:limit]


def save_messages(case_id: str, messages: list[dict], start: int) -> int:
    """Store chat messages[start:] as rows. Returns the new count of saved messages.
    Idempotent (unique case_id+seq), so retrying after a failure never duplicates rows."""
    if not _use_supabase() or start >= len(messages):
        return len(messages)
    rows = [{"case_id": case_id, "seq": i, "role": m["role"], "content": m["content"]}
            for i, m in enumerate(messages) if i >= start]
    try:
        _sb().table(config.SUPABASE_MESSAGES_TABLE).upsert(rows, on_conflict="case_id,seq").execute()
        return len(messages)
    except Exception as e:
        _warn("save_messages", e)
        return start  # retry these next turn; the transcript is also inside the case record


def record_turn(session) -> None:
    """Called after every chat turn: keeps the case row and per-message rows up to date."""
    case = load_case(session.case_id) or {"case_id": session.case_id, "status": "intake",
                                          "review_mode": config.REVIEW_MODE}
    case["transcript"] = session.messages
    case["profile"] = session.profile
    save_case(case)
    session.saved_messages = save_messages(session.case_id, session.messages, session.saved_messages)