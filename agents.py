"""The three agents: Intake -> Assessment -> Reviewer (stand-in doctor)."""
from __future__ import annotations

import copy
import json

import prompts
from llm import LLMError


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _same(a, b) -> bool:
    return str(a).strip().lower() == str(b).strip().lower()


def apply_review_changes(draft: dict, changes: dict) -> dict:
    """Apply the reviewer's corrections to a copy of the draft (deterministic, no LLM)."""
    a = copy.deepcopy(draft or {})
    c = changes or {}
    if c.get("urgency") in {"emergency", "urgent", "routine", "self_care"}:
        a["urgency"] = c["urgency"]
    if c.get("summary"):
        a["summary"] = c["summary"]

    def drop(key, names, field=None):
        names = [n for n in (names or []) if n]
        if names:
            a[key] = [x for x in (a.get(key) or [])
                      if not any(_same(x.get(field) if field and isinstance(x, dict) else x, n) for n in names)]

    drop("possible_conditions", c.get("remove_conditions"), "name")
    drop("suggested_tests", c.get("remove_tests"), "test")
    drop("guidance", c.get("remove_guidance"))
    drop("medication_suggestions", c.get("remove_medications"), "name")
    a.setdefault("possible_conditions", []).extend(x for x in c.get("add_conditions") or [] if isinstance(x, dict))
    a.setdefault("suggested_tests", []).extend(x for x in c.get("add_tests") or [] if isinstance(x, dict))
    a.setdefault("guidance", []).extend(str(x) for x in c.get("add_guidance") or [])
    a.setdefault("when_to_see_doctor", []).extend(str(x) for x in c.get("add_warning_signs") or [])
    for m in a.get("medication_suggestions") or []:
        if any(_same(m.get("name"), n) for n in c.get("remove_doses") or []):
            m["dose"] = None
        for name, text in (c.get("edit_cautions") or {}).items():
            if _same(m.get("name"), name):
                m["cautions"] = text
    return a


class IntakeAgent:
    def __init__(self, llm):
        self.llm = llm

    def step(self, transcript: list[dict], profile: dict) -> dict:
        convo = "\n".join(f"{m['role'].upper()}: {m['content']}" for m in transcript[-12:])
        user = (f"Patient profile so far:\n{_dump(profile)}\n\nConversation:\n{convo}\n\nWrite your next turn as JSON.")
        out = self.llm.chat_json(prompts.INTAKE_SYSTEM, user, max_tokens=700)
        out.setdefault("reply", "Could you tell me a little more?")
        updates = out.get("profile_updates") or out.get("patient_profile") or {}
        out["profile_updates"] = updates if isinstance(updates, dict) else {}
        out["intake_complete"] = bool(out.get("intake_complete"))
        out["emergency"] = bool(out.get("emergency"))
        return out


class AssessmentAgent:
    def __init__(self, llm):
        self.llm = llm

    def run(self, profile: dict, sources_text: str) -> dict:
        user = (f"PATIENT PROFILE:\n{_dump(profile)}\n\nREFERENCE EXCERPTS:\n{sources_text or '(none available)'}\n\n"
                "Produce the draft assessment JSON.")
        return self.llm.chat_json(prompts.ASSESSMENT_SYSTEM, user, max_tokens=2500)


class ReviewerAgent:
    """Stands in for a doctor in this MVP. Replace with the human Review Console in production."""

    def __init__(self, llm):
        self.llm = llm

    def run(self, profile: dict, draft: dict, sources_text: str, checks: dict) -> dict:
        user = (f"PATIENT PROFILE:\n{_dump(profile)}\n\nDRAFT ASSESSMENT:\n{_dump(draft)}\n\n"
                f"AUTOMATED SAFETY CHECKS:\n{_dump(checks)}\n\n"
                f"REFERENCE EXCERPTS:\n{sources_text or '(none available)'}\n\nReturn your review JSON.")
        try:
            review = self.llm.chat_json(prompts.REVIEWER_SYSTEM, user, max_tokens=2000)
        except LLMError as e:
            # Fail safe: if the reviewer can't produce a review, nothing gets through.
            return {"decision": "rejected", "confidence": 0.0,
                    "review_notes": [f"Reviewer failed: {e}. Defaulting to safe rejection."],
                    "safety_issues": ["review unavailable"], "revised_assessment": draft,
                    "patient_note": "We couldn't complete the review of your assessment. Please consult a doctor."}
        if review.get("decision") not in {"approved", "modified", "rejected"}:
            review["decision"] = "rejected"
            review.setdefault("review_notes", []).append("Invalid decision value; defaulted to rejected.")
        if not isinstance(review.get("revised_assessment"), dict):   # normal path: apply the change list
            changes = review.get("changes") if review["decision"] == "modified" else {}
            review["revised_assessment"] = apply_review_changes(draft, changes if isinstance(changes, dict) else {})
        review.setdefault("review_notes", [])
        review.setdefault("safety_issues", [])
        review.setdefault("patient_note", "")
        return review
