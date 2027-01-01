"""Turns a reviewed assessment into what the patient sees.

build_patient_view()  -> structured, already safety-filtered dict (the web UI draws this as cards)
render_markdown(view) -> the same content as markdown (stored in the database / Review Console)

All filtering happens in build_patient_view, in plain code (no LLM), so it can't be talked around.
"""
from __future__ import annotations

import config

NONE_WORDS = {"", "none", "no", "nil", "na", "n/a", "not known", "unknown", "nothing"}

URGENCY = {
    "emergency": ("🚨", "Seek emergency care now",
                  f"Call {config.EMERGENCY_NUMBER} / {config.AMBULANCE_NUMBER} or go to the nearest hospital."),
    "urgent": ("⚠️", "See a doctor within 24 hours", "Your symptoms need a doctor's examination soon."),
    "routine": ("🩺", "Book a doctor's visit in the next few days", "This doesn't look urgent, but it should be checked."),
    "self_care": ("🏠", "Can likely be managed at home for now", "Watch for the warning signs below."),
}
DECISION_LABEL = {"approved": "Approved", "modified": "Approved with changes", "rejected": "Not approved"}
LIKELIHOOD = {"high": "more likely", "medium": "possible", "low": "less likely"}
ORGAN_DISEASE_WORDS = ("liver", "hepat", "cirrhosis", "kidney", "renal", "ckd", "dialysis")


def as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, list):
        return [x for x in v if x not in (None, "")]
    return [v]


def _age(profile: dict) -> float | None:
    try:
        return float(profile.get("age")) if profile.get("age") not in (None, "") else None
    except (TypeError, ValueError):
        return None


def pregnant_or_breastfeeding(profile: dict) -> bool:
    """True for pregnant / breastfeeding / not sure; False for "not pregnant", "no", "not applicable"."""
    s = str(profile.get("pregnancy_status") or "").strip().lower()
    if not s or s.startswith(("not ", "no", "non")) or s in {"n/a", "na"}:
        return s == "not sure"
    return "pregnan" in s or "breast" in s or "unsure" in s


def medication_allowed(profile: dict) -> tuple[bool, str]:
    """Hard rules on when AI-reviewed medicine suggestions may be shown to a patient at all."""
    age = _age(profile)
    if age is not None and age < 12:
        return False, "children need a doctor to choose any medicine and dose"
    if pregnant_or_breastfeeding(profile):
        return False, "medicines during pregnancy or breastfeeding must be chosen by a doctor"
    return True, ""


def dose_allowed(profile: dict) -> tuple[bool, str]:
    """Hard rules on when an AI-reviewed (not doctor-reviewed) dose may be shown."""
    if config.DOSE_MODE != "adult_otc":
        return False, "doses are switched off"
    age = _age(profile)
    if age is None:
        return False, "age is unknown"
    if age < 18:
        return False, "doses for under-18s depend on weight and must come from a doctor"
    if age >= 65:
        return False, "doses for older adults should be checked by a doctor or pharmacist"
    if pregnant_or_breastfeeding(profile):
        return False, "doses during pregnancy or breastfeeding must come from a doctor"
    history = " ".join(str(h) for h in as_list(profile.get("medical_history"))).lower()
    if any(w in history for w in ORGAN_DISEASE_WORDS):
        return False, "liver or kidney conditions change safe doses"
    return True, ""


def build_patient_view(profile: dict, review: dict, reviewer_label: str = config.REVIEWER_LABEL,
                       human_reviewed: bool = False) -> dict:
    """human_reviewed=True means a real doctor approved this; their medicine and dose choices are shown as written."""
    decision = review.get("decision", "rejected")
    view = {"decision": decision, "decision_label": DECISION_LABEL.get(decision, decision),
            "reviewer_label": reviewer_label, "human_reviewed": human_reviewed,
            "reviewer_note": review.get("patient_note") or "", "disclaimer": config.DISCLAIMER_SHORT}
    if decision == "rejected":
        view["rejected_message"] = review.get("patient_note") or "An automated assessment isn't suitable for your situation."
        view["reviewer_note"] = ""
        return view

    a = review.get("revised_assessment") or {}
    urgency = a.get("urgency") if a.get("urgency") in URGENCY else "routine"
    icon, title, sub = URGENCY[urgency]
    view.update(urgency=urgency, urgency_icon=icon, urgency_title=title, urgency_text=sub,
                summary=a.get("summary", ""),
                conditions=[{"name": c.get("name", "?"), "likelihood": LIKELIHOOD.get(c.get("likelihood"), "possible"),
                             "reasoning": c.get("reasoning", "")}
                            for c in as_list(a.get("possible_conditions")) if isinstance(c, dict)],
                tests=[t if isinstance(t, dict) else {"test": str(t), "purpose": ""} for t in as_list(a.get("suggested_tests"))],
                guidance=[str(g) for g in as_list(a.get("guidance"))])

    meds = [m for m in as_list(a.get("medication_suggestions")) if isinstance(m, dict)]
    med_view = {"blocked_reason": None, "items": [], "notes": []}
    if meds:
        ok, why = (True, "") if human_reviewed else medication_allowed(profile)
        dose_ok, dose_why = dose_allowed(profile)
        if not ok:
            med_view["blocked_reason"] = why
        else:
            shown = meds if human_reviewed else [m for m in meds if str(m.get("type", "")).upper() == "OTC"]
            any_dose_hidden = False
            for m in shown:
                d = m.get("dose") if isinstance(m.get("dose"), dict) else None
                show_dose = bool(d) and (human_reviewed or (dose_ok and d.get("verified")))
                any_dose_hidden = any_dose_hidden or (bool(d) and not show_dose)
                med_view["items"].append({
                    "name": m.get("name", "?"),
                    "kind": "over the counter" if str(m.get("type", "")).upper() == "OTC" else "prescribed by your doctor",
                    "rationale": m.get("rationale", ""), "caution": m.get("cautions", ""),
                    "dose": {k: d.get(k, "") for k in ("amount", "frequency", "max_daily", "duration", "source_ref")}
                    if show_dose else None})
            if any_dose_hidden and not dose_ok:
                med_view["notes"].append(f"Doses aren't shown here because {dose_why}.")
            if len(shown) < len(meds):
                med_view["notes"].append("Some treatment options need a doctor's prescription. Please discuss them with "
                                         "a doctor; do not take prescription medicines without one.")
        med_view["notes"].append("Tell the doctor or pharmacist about all your current medicines and allergies "
                                 "before taking anything new.")
    view["medicines"] = med_view if meds else None

    seen, warn = set(), []
    for w in as_list(a.get("when_to_see_doctor")) + as_list(a.get("red_flags")):
        if str(w).lower() not in seen:
            seen.add(str(w).lower())
            warn.append(str(w))
    view["warning_signs"] = warn
    return view


def format_dose(d: dict) -> str:
    text = f"**Dose:** {d.get('amount', '')}".strip()
    if d.get("frequency"):
        text += f", {d['frequency']}"
    text += "."
    if d.get("max_daily"):
        text += f" **Do not take more than {d['max_daily']}.**"
    if d.get("duration"):
        text += f" Use for {d['duration']} at most; see a doctor if you still need it after that."
    if d.get("source_ref"):
        text += f" _(Source: {d['source_ref']})_"
    return text


def render_markdown(v: dict) -> str:
    out = [f"### Your preliminary assessment\n_Reviewed by: {v['reviewer_label']} — **{v['decision_label']}**_\n"]
    if v["decision"] == "rejected":
        out.append(v["rejected_message"])
        out.append("\n**Please consult a doctor in person** so they can examine you properly. If you feel worse or "
                   f"develop new severe symptoms, call {config.EMERGENCY_NUMBER} / {config.AMBULANCE_NUMBER}.")
        out.append(f"\n---\n<small>{v['disclaimer']}</small>")
        return "\n".join(out)
    out.append(f"{v['urgency_icon']} **{v['urgency_title']}.** {v['urgency_text']}")
    if v.get("summary"):
        out.append(f"\n**What we understood:** {v['summary']}")
    if v.get("conditions"):
        out.append("\n**Possible explanations** (not a diagnosis):")
        out += [f"- **{c['name']}** ({c['likelihood']}) — {c['reasoning']}" for c in v["conditions"]]
    if v.get("tests"):
        out.append("\n**Tests a doctor may consider:**")
        out += [f"- {t.get('test', '?')} — {t.get('purpose', '')}" for t in v["tests"]]
    if v.get("guidance"):
        out.append("\n**What you can do now:**")
        out += [f"- {g}" for g in v["guidance"]]
    med = v.get("medicines")
    if med:
        out.append("\n**About medicines:**")
        if med["blocked_reason"]:
            out.append(f"- We are not suggesting any medicine here because {med['blocked_reason']}. Please ask a doctor.")
        for m in med["items"]:
            line = f"- **{m['name']}** ({m['kind']}) — {m['rationale']}."
            if m["dose"]:
                line += f"\n  {format_dose(m['dose'])} Check that the strength on your pack matches before taking it."
            else:
                line += " Use only as directed on the label or by a pharmacist."
            if m["caution"]:
                line += f" _Caution: {m['caution']}_"
            out.append(line)
        out += [f"- {n}" for n in med["notes"]]
    if v.get("warning_signs"):
        out.append("\n**Get medical help promptly if:**")
        out += [f"- {w}" for w in v["warning_signs"]]
    if v.get("reviewer_note"):
        out.append(f"\n**Note from the reviewer:** {v['reviewer_note']}")
    out.append(f"\n---\n<small>{v['disclaimer']}</small>")
    return "\n".join(out)


def compose_patient_response(profile: dict, review: dict, reviewer_label: str = config.REVIEWER_LABEL,
                             human_reviewed: bool = False) -> str:
    return render_markdown(build_patient_view(profile, review, reviewer_label, human_reviewed))
