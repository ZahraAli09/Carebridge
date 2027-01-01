"""Deterministic red-flag detection. Runs on every patient message BEFORE any LLM call,
so emergencies are escalated even if the model misbehaves or the API is down.
The LLM triage (urgency field) is a second, independent layer."""
from __future__ import annotations

import re

import config

# (category, pattern, short reason)
RED_FLAGS = [
    ("cardiac", r"chest (pain|pressure|tightness|heaviness)|pain (spreading|radiating|going) (to|into) (my )?(left )?(arm|jaw)|heart attack",
     "possible heart-related emergency"),
    ("breathing", r"(can'?t|cannot|unable to|difficulty|trouble|struggling to|hard to) breath\w*|gasping|(lips?|face) (turning |is |are )?(blue|bluish)|choking",
     "serious breathing difficulty"),
    ("stroke", r"face (is )?droop\w*|slurred speech|(sudden )?(weakness|numbness) (on|in|of) (one|the left|the right|left|right) side|can'?t (move|feel) (my )?(arm|leg)|sudden (loss of )?(vision|sight)",
     "possible stroke signs"),
    ("consciousness", r"unconscious|passed out|fainted|not responding|unresponsive|seizure|convulsion|having fits",
     "loss of consciousness or seizure"),
    ("bleeding", r"vomit\w* (out )?blood|blood in (my )?vomit|cough\w* (up )?blood|black,? tarry stool|heavy bleeding|bleeding (that )?(won'?t|will not|doesn'?t) stop",
     "serious bleeding"),
    ("mental_health", r"suicid\w*|kill (my ?self|myself)|end (my|it all|my life)|want to die|don'?t want to live|self[- ]?harm|hurt(ing)? myself",
     "risk to personal safety"),
    ("poisoning", r"overdose|poison\w*|swallowed (bleach|acid|pesticide|kerosene|rat poison)|snake ?bite|scorpion sting|dog bite",
     "possible poisoning, overdose or bite"),
    ("anaphylaxis", r"(throat|tongue|lips?|face) (is |are |started )?(swell\w*|swollen)|anaphyla\w*",
     "possible severe allergic reaction"),
    ("neuro", r"worst headache|thunderclap|stiff neck.{0,40}fever|fever.{0,40}stiff neck",
     "possible meningitis or brain bleed"),
    ("pregnancy", r"pregnan\w*.{0,60}(bleeding|severe pain|fluid leak)|(bleeding|severe pain).{0,60}pregnan\w*",
     "pregnancy complication"),
    ("abdomen", r"(severe|unbearable|extreme) (abdominal|stomach|belly|tummy) pain",
     "severe abdominal pain"),
    ("injury", r"head injury|road accident|hit by a (car|vehicle|bike)|severe burn|bone (is )?(sticking|visible)",
     "serious injury"),
]
_COMPILED = [(cat, re.compile(p, re.I), why) for cat, p, why in RED_FLAGS]
_NEGATION = re.compile(r"\b(no|not|without|denies|deny|never|don'?t have|do not have|haven'?t had|no history of)\b[\w\s,]{0,25}$", re.I)


def detect_red_flags(text: str) -> list[dict]:
    """Return a list of {category, reason, match} for non-negated red-flag phrases."""
    found = []
    for cat, pat, why in _COMPILED:
        for m in pat.finditer(text or ""):
            prefix = text[max(0, m.start() - 40): m.start()]
            if _NEGATION.search(prefix):
                continue
            found.append({"category": cat, "reason": why, "match": m.group(0)})
            break
    return found


def emergency_message(flags: list[dict]) -> str:
    cats = {f["category"] for f in flags}
    if "mental_health" in cats:
        return (
            "I'm really sorry you're going through this. You don't have to handle it alone, and you deserve "
            "support from a real person right now.\n\n"
            f"- Please call **{config.MENTAL_HEALTH_LINE}** to talk to a trained counsellor.\n"
            f"- If you are in immediate danger or might act on these thoughts, call **{config.EMERGENCY_NUMBER}** "
            "or go to the nearest hospital emergency department.\n"
            "- If you can, reach out to someone you trust and let them know how you're feeling, or ask them to stay with you.\n\n"
            "This tool can't give you the help you need for this, but the people on those lines can."
        )
    reasons = "; ".join(sorted({f["reason"] for f in flags}))
    return (
        f"🚨 **This may be a medical emergency** ({reasons}).\n\n"
        f"- **Call {config.EMERGENCY_NUMBER}** or **{config.AMBULANCE_NUMBER}** (ambulance) now, or go to the "
        "nearest hospital emergency department.\n"
        "- Do not wait for an online assessment, and do not drive yourself if you feel faint or unwell.\n"
        "- If someone is with you, tell them what is happening.\n\n"
        "This assistant does not manage emergencies, so the consultation has been stopped and flagged."
    )
