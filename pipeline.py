"""Orchestrates one consultation:

 intake form -> [red-flag rules] -> Intake Agent (1-2 follow-up rounds) -> retrieve PDFs -> Assessment Agent
             -> automated checks -> Reviewer Agent (AI stand-in doctor)  OR  human Review Console
             -> dose verification -> deterministic composer -> patient

Progress is reported through an optional `emit(event: dict)` callback so the web UI can show live stages.
"""
from __future__ import annotations

import re
import time
import traceback
import uuid
from dataclasses import dataclass, field

import config
from agents import AssessmentAgent, IntakeAgent, ReviewerAgent
from composer import NONE_WORDS, as_list, build_patient_view, medication_allowed, render_markdown
from knowledge_base import KnowledgeBase
from llm import LLM, LLMError
from safety import detect_red_flags, emergency_message
from storage import load_case, now, record_turn, save_case

STAGES = {
    "intake": "Reading your answers",
    "retrieving": "Searching medical guidelines",
    "assessing": "Preparing your assessment",
    "reviewing": "AI safety check" if config.REVIEW_MODE == "human" else "Reviewer is checking it",
    "finalizing": "Sending to the doctor" if config.REVIEW_MODE == "human" else "Finalising",
}


@dataclass
class CareSession:
    case_id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    messages: list = field(default_factory=list)
    profile: dict = field(default_factory=dict)
    state: str = "form"   # form | intake | pending_review | completed | escalated
    intake_turns: int = 0
    red_flags: list = field(default_factory=list)
    saved_messages: int = 0   # how many messages are already stored in the messages table
    last_items: list = field(default_factory=list)   # what the last turn produced, for the UI
    view: dict | None = None                          # final patient view (result card)
    timings: dict = field(default_factory=dict)


# ---------- intake form ----------
DURATIONS = {"today": "less than a day", "1-3d": "1-3 days", "4-7d": "4-7 days", "1-4w": "1-4 weeks", ">1m": "more than a month"}


def _split(text) -> list[str]:
    if isinstance(text, list):
        return [str(t).strip() for t in text if str(t).strip()]
    return [t.strip() for t in re.split(r"[,;\n]", str(text or "")) if t.strip()]


def profile_from_form(form: dict) -> dict:
    conditions = [c for c in _split(form.get("conditions")) if c.lower() != "none"] + _split(form.get("conditions_other"))
    meds = _split(form.get("medications"))
    allergies = _split(form.get("allergies"))
    sex = str(form.get("sex", "")).lower() or None
    preg = form.get("pregnancy") or None
    return {
        "age": int(form["age"]) if str(form.get("age", "")).strip().isdigit() else None,
        "sex": sex,
        "pregnancy_status": preg if sex == "female" else "not applicable",
        "chief_complaint": str(form.get("complaint", "")).strip(),
        "symptoms": [str(form.get("complaint", "")).strip()],
        "duration": DURATIONS.get(form.get("duration"), form.get("duration") or None),
        "severity": form.get("severity") or None,
        "medical_history": conditions or ["none"],
        "current_medications": meds or ["none"],
        "allergies": allergies or ["none"],
    }


def validate_form(form: dict) -> str | None:
    age = str(form.get("age", "")).strip()
    if not age.isdigit() or not 0 <= int(age) <= 120:
        return "Please enter a valid age."
    if str(form.get("sex", "")).lower() not in {"male", "female", "other"}:
        return "Please choose a gender."
    if len(str(form.get("complaint", "")).strip()) < 3:
        return "Please describe your main concern."
    if not form.get("duration"):
        return "Please tell us how long you've had it."
    return None


def form_summary(p: dict) -> str:
    preg = f" · {p['pregnancy_status']}" if p.get("sex") == "female" and p.get("pregnancy_status") not in (None, "not applicable") else ""
    return (f"Age {p.get('age')} · {str(p.get('sex', '')).capitalize()}{preg}\n"
            f"Main concern: {p.get('chief_complaint')}\n"
            f"For: {p.get('duration')} · Severity: {p.get('severity') or 'not given'}\n"
            f"Conditions: {', '.join(p['medical_history'])}\n"
            f"Medicines: {', '.join(p['current_medications'])}\n"
            f"Allergies: {', '.join(p['allergies'])}")


def merge_profile(old: dict, new: dict) -> dict:
    merged = dict(old)
    for k, v in (new or {}).items():
        if v not in (None, "", [], {}):
            merged[k] = v
    return merged


def build_query(profile: dict) -> str:
    parts = [profile.get("chief_complaint", "")] + as_list(profile.get("symptoms"))
    parts += [str(profile.get("duration", ""))] + as_list(profile.get("medical_history"))
    return " ".join(str(p) for p in parts if p).strip()


def format_sources(hits: list[dict]) -> str:
    return "\n\n".join(f"[{h['tag']}] ({h['collection']} | {h['source']} p.{h['page']})\n{h['text']}" for h in hits)


def automated_checks(profile: dict, draft: dict, kb: KnowledgeBase) -> dict:
    """Rule-based checks handed to the reviewer (and stored for audit)."""
    checks = {"allergy_conflicts": [], "found_in_medicines_list": [], "not_in_medicines_list": [], "patient_flags": []}
    allergies = [str(a).lower().strip() for a in as_list(profile.get("allergies"))
                 if str(a).lower().strip() not in NONE_WORDS]
    current = [str(m).lower() for m in as_list(profile.get("current_medications"))]
    med_col = config.MEDICINE_COLLECTION if config.MEDICINE_COLLECTION in kb.collections else None
    for med in as_list(draft.get("medication_suggestions")):
        name = str(med.get("name", "")).strip()
        generic = re.sub(r"\s*\d.*$", "", name).strip() or name
        low = generic.lower()
        for a in allergies:
            if a and (a in low or low in a):
                checks["allergy_conflicts"].append(f"{name} vs allergy '{a}'")
        for c in current:
            if low and low in c:
                checks["patient_flags"].append(f"{name} - patient may already be taking this ({c})")
        if kb.ready and med_col:
            (checks["found_in_medicines_list"] if kb.exact_lookup(generic, med_col, 1)
             else checks["not_in_medicines_list"]).append(name)
    ok, why = medication_allowed(profile)
    if not ok:
        checks["patient_flags"].append(f"Medicines will be hidden from patient: {why}")
    try:
        if profile.get("age") is not None and float(profile["age"]) >= 65:
            checks["patient_flags"].append("Older adult (65+): check kidney function, falls risk, interactions")
    except (TypeError, ValueError):
        pass
    if not kb.ready:
        checks["patient_flags"].append("Knowledge base not loaded - assessment is not grounded in reference PDFs")
    return checks


def verify_doses(assessment: dict, hits: list[dict]) -> list[str]:
    """Keep a dose only if its numbers literally appear in the PDF passage it cites and it has a max daily dose.
    Verified doses get `verified: True` and a readable `source_ref`; others are removed. Returns notes for the audit log."""
    by_tag = {h.get("tag"): h for h in hits}
    notes = []
    for m in as_list(assessment.get("medication_suggestions")):
        d = m.get("dose")
        if not d:
            continue
        name = m.get("name", "?")
        if not isinstance(d, dict):
            m["dose"] = None
            notes.append(f"{name}: dose removed (not structured)")
            continue
        d.pop("verified", None)
        src = by_tag.get(str(d.get("source", "")).strip("[] "))
        nums = re.findall(r"\d+(?:\.\d+)?", str(d.get("amount", "")))
        problems = []
        if str(m.get("type", "")).upper() != "OTC":
            problems.append("not an OTC medicine")
        if not src:
            problems.append(f"cited source '{d.get('source')}' not found")
        elif not nums:
            problems.append("no amount given")
        else:
            text = src["text"]
            missing = [n for n in nums if not re.search(rf"(?<![\d.]){re.escape(n)}(?![\d.])", text)]
            if missing:
                problems.append(f"amount {missing} not in {src['source']} p.{src['page']}")
            if "kg" in str(d.get("amount", "")).lower():
                problems.append("weight-based (mg/kg) dose")
        if not str(d.get("max_daily", "")).strip():
            problems.append("no maximum daily dose")
        if problems:
            m["dose"] = None
            notes.append(f"{name}: dose removed ({'; '.join(problems)})")
        else:
            d["verified"] = True
            d["source_ref"] = f"{src['source']}, page {src['page']}"
            notes.append(f"{name}: dose verified against {d['source_ref']}")
    return notes


class CarePipeline:
    def __init__(self, kb: KnowledgeBase | None = None, intake_llm=None, assessment_llm=None, reviewer_llm=None):
        self.kb = kb or KnowledgeBase()
        if not self.kb.ready:
            self.kb.load()
        self.intake = IntakeAgent(intake_llm or LLM(config.backends_for("INTAKE")))
        self.assessor = AssessmentAgent(assessment_llm or LLM(config.backends_for("ASSESSMENT")))
        self.reviewer = ReviewerAgent(reviewer_llm or LLM(config.backends_for("REVIEWER")))

    def models_used(self) -> dict:
        return {"assessment": getattr(self.assessor.llm, "last_used", None),
                "reviewer": getattr(self.reviewer.llm, "last_used", None)}

    def new_session(self) -> CareSession:
        return CareSession()

    # ---------- entry points ----------
    def submit_form(self, s: CareSession, form: dict, emit=None) -> list[str]:
        """First step: the structured form (age, sex, complaint, duration, ...)."""
        s.profile = merge_profile(s.profile, profile_from_form(form))
        s.state = "intake"
        check = " ".join([str(form.get("complaint", "")), str(form.get("details", ""))])
        return self.handle(s, form_summary(s.profile), emit=emit, red_flag_text=check)

    def handle(self, s: CareSession, text: str, emit=None, red_flag_text: str | None = None) -> list[str]:
        emit = emit or (lambda e: None)
        s.messages.append({"role": "user", "content": text})
        try:
            items = self._handle(s, text if red_flag_text is None else red_flag_text, emit)
        except Exception as e:
            traceback.print_exc()
            items = [{"kind": "text", "text": f"Sorry, something went wrong on our side ({type(e).__name__}). Please try "
                      f"again. If you feel unwell, please contact a doctor or call {config.EMERGENCY_NUMBER}."}]
        for it in items:
            s.messages.append({"role": "assistant", "content": it["text"]})
        s.last_items = items
        try:
            record_turn(s)   # save conversation after every turn (Supabase or local)
        except Exception:
            traceback.print_exc()   # never let a storage problem break the chat
        return [it["text"] for it in items]

    def _handle(self, s: CareSession, check_text: str, emit) -> list[dict]:
        if s.state == "escalated":
            return [self._emergency_item(s.red_flags or [{"category": "general", "reason": "earlier warning signs"}])]
        if s.state in ("completed", "pending_review"):
            return [{"kind": "text", "text": "This consultation has been submitted. Start a new consultation for a new concern."}]

        flags = detect_red_flags(check_text)
        if flags:
            return [self._escalate(s, flags)]

        emit({"type": "stage", "stage": "intake", "label": STAGES["intake"]})
        s.intake_turns += 1
        result = self.intake.step(s.messages, s.profile)
        s.profile = merge_profile(s.profile, result["profile_updates"])
        if result["emergency"]:
            return [self._escalate(s, [{"category": "llm_triage", "reason": "warning signs noticed by the intake agent",
                                        "match": check_text[:100]}])]
        if result["intake_complete"] or s.intake_turns > config.MAX_INTAKE_TURNS:
            return [{"kind": "text", "text": result["reply"]}, self.run_assessment(s, emit)]
        return [{"kind": "text", "text": result["reply"]}]

    def _emergency_item(self, flags: list[dict]) -> dict:
        return {"kind": "emergency", "text": emergency_message(flags),
                "mental_health": any(f.get("category") == "mental_health" for f in flags)}

    def _escalate(self, s: CareSession, flags: list[dict]) -> dict:
        s.state, s.red_flags = "escalated", flags
        save_case({"case_id": s.case_id, "status": "escalated", "review_mode": config.REVIEW_MODE,
                   "profile": s.profile, "red_flags": flags, "transcript": s.messages})
        return self._emergency_item(flags)

    # ---------- assessment + review ----------
    def retrieve(self, profile: dict) -> list[dict]:
        if not self.kb.ready:
            return []
        q = build_query(profile)
        if not q:
            return []
        qvec = self.kb.embed([q])[0]          # embed once, search both collections
        cols = self.kb.collections
        dis_col = config.DISEASE_COLLECTION if config.DISEASE_COLLECTION in cols else None
        hits = self.kb.search(q, k=config.TOP_K_DISEASE, collection=dis_col, qvec=qvec)
        if config.MEDICINE_COLLECTION in cols:
            hits += self.kb.search(q + " treatment medicine", k=config.TOP_K_MEDICINE,
                                   collection=config.MEDICINE_COLLECTION, qvec=qvec)
        seen, unique = set(), []
        for h in hits:
            if h["id"] not in seen:
                seen.add(h["id"])
                unique.append(h)
        for i, h in enumerate(unique, 1):
            h["tag"] = f"S{i}"
        return unique

    def run_assessment(self, s: CareSession, emit=None) -> dict:
        emit = emit or (lambda e: None)
        t0 = time.perf_counter()
        timings = {}

        def lap(name, start):
            timings[name] = round(time.perf_counter() - start, 2)

        emit({"type": "stage", "stage": "retrieving", "label": STAGES["retrieving"]})
        t = time.perf_counter()
        hits = self.retrieve(s.profile)
        lap("retrieval", t)
        sources_text = format_sources(hits)
        case = {"case_id": s.case_id, "review_mode": config.REVIEW_MODE, "profile": s.profile,
                "transcript": s.messages, "retrieved_sources": hits, "created_at": now()}

        emit({"type": "stage", "stage": "assessing", "label": STAGES["assessing"]})
        t = time.perf_counter()
        try:
            draft = self.assessor.run(s.profile, sources_text)
        except LLMError as e:
            case.update(status="error", error=str(e))
            save_case(case)
            s.state = "completed"
            return {"kind": "text", "text": "We couldn't prepare your assessment right now. Please consult a doctor "
                                            f"directly. If symptoms are severe, call {config.EMERGENCY_NUMBER}."}
        lap("assessment", t)
        case["draft_assessment"] = draft
        case["models_used"] = self.models_used()

        if draft.get("urgency") == "emergency":
            flags = [{"category": "llm_triage", "reason": "assessment agent rated this an emergency", "match": ""}]
            case.update(status="escalated", red_flags=flags)
            save_case(case)
            s.state, s.red_flags = "escalated", flags
            return self._emergency_item(flags)

        checks = automated_checks(s.profile, draft, self.kb)
        case["automated_checks"] = checks

        review, dose_checks = None, []
        if config.REVIEW_MODE != "human" or config.AI_PRECHECK:
            emit({"type": "stage", "stage": "reviewing", "label": STAGES["reviewing"]})
            t = time.perf_counter()
            review = self.reviewer.run(s.profile, draft, sources_text, checks)
            lap("review", t)
            dose_checks = verify_doses(review.get("revised_assessment") or {}, hits)
        emit({"type": "stage", "stage": "finalizing", "label": STAGES["finalizing"]})
        timings["total"] = round(time.perf_counter() - t0, 2)
        s.timings = timings
        print("[timing] " + " · ".join(f"{k} {v}s" for k, v in timings.items()))
        case.update(ai_review=review, dose_checks=dose_checks, timings=timings, models_used=self.models_used())

        if config.REVIEW_MODE == "human":
            # Doctor-first: nothing is sent to the patient until a doctor approves it in /doctor.
            case["status"] = "pending_review"
            save_case(case)
            s.state = "pending_review"
            return {"kind": "pending", "text": "Your assessment is ready and is waiting for a doctor to review it. "
                    "It will appear here as soon as it's approved; keep this page open. If you feel worse "
                    f"meanwhile, call {config.EMERGENCY_NUMBER} or see a doctor."}

        view = build_patient_view(s.profile, review)
        final = render_markdown(view)
        s.view = view
        case.update(status="ai_reviewed", final_response=final, final_view=view)
        save_case(case)
        s.state = "completed"
        return {"kind": "result", "text": final, "view": view}

    def ai_review_existing_case(self, case_id: str) -> dict:
        """Used by the Review Console to run the AI reviewer on a pending case."""
        case = load_case(case_id)
        sources_text = format_sources(case.get("retrieved_sources", []))
        review = self.reviewer.run(case["profile"], case["draft_assessment"], sources_text,
                                   case.get("automated_checks", {}))
        case["ai_review"] = review
        case["dose_checks"] = verify_doses(review.get("revised_assessment") or {}, case.get("retrieved_sources", []))
        save_case(case)
        return case


# ---------- doctor review (used by the /doctor console) ----------
def doctor_starting_assessment(case: dict) -> dict:
    """What the doctor's editor starts from: the AI-checked version if the pre-check ran, else the draft."""
    review = case.get("ai_review") or {}
    if review.get("decision") in ("approved", "modified") and isinstance(review.get("revised_assessment"), dict):
        return review["revised_assessment"]
    return case.get("draft_assessment") or {}


def doctor_review(case: dict, doctor_name: str, decision: str, assessment: dict,
                  patient_note: str = "", notes: str = "") -> dict:
    """Record the doctor's decision and build the patient's answer. Returns the updated case (not yet saved)."""
    if decision not in ("approved", "modified", "rejected"):
        raise ValueError("decision must be approved, modified or rejected")
    name = (doctor_name or "").strip() or "Reviewing doctor"
    human = {"reviewer": name, "decision": decision, "revised_assessment": assessment or {},
             "patient_note": (patient_note or "").strip(), "notes": (notes or "").strip(), "reviewed_at": now()}
    view = build_patient_view(case.get("profile") or {}, human, reviewer_label=name, human_reviewed=True)
    case["human_review"] = human
    case["final_view"], case["final_response"] = view, render_markdown(view)
    case["status"] = "human_reviewed"
    return case