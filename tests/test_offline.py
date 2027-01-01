"""Offline tests: no API key or embedding model needed.   Run:  python -m pytest tests -q   (or python tests/test_offline.py)"""
import json
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config  # noqa: E402

_tmp = Path(tempfile.mkdtemp())
config.CASES_DIR = _tmp / "cases"
config.STORAGE_BACKEND = "local"   # tests never touch your real Supabase, whatever .env says
config.REVIEW_MODE = "ai"          # most tests check the AI-only path; doctor-mode tests switch it themselves

from composer import compose_patient_response  # noqa: E402
from knowledge_base import KnowledgeBase, chunk_text  # noqa: E402
from pipeline import CarePipeline  # noqa: E402
from safety import detect_red_flags  # noqa: E402


class FakeKB(KnowledgeBase):
    """Bag-of-letters 'embeddings' so tests run without downloading a model."""
    def embed(self, texts):
        v = np.zeros((len(texts), 26), dtype=np.float32)
        for i, t in enumerate(texts):
            for ch in t.lower():
                if "a" <= ch <= "z":
                    v[i, ord(ch) - 97] += 1
        return v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-9)


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)

    def chat_json(self, system, user, max_tokens=0, retries=1):
        return self.replies.pop(0)


DRAFT = {
    "summary": "Adult with 2 days of fever and body ache.", "urgency": "self_care", "red_flags": [],
    "possible_conditions": [{"name": "Viral fever", "likelihood": "high", "reasoning": "short fever, aches", "sources": ["S1"]}],
    "suggested_tests": [{"test": "CBC", "purpose": "if fever > 3 days"}],
    "guidance": ["Rest and drink plenty of fluids"],
    "medication_suggestions": [
        {"name": "Paracetamol", "type": "OTC", "dose_note": "As per label", "rationale": "for fever", "cautions": "avoid with liver disease", "sources": ["S2"]},
        {"name": "Ibuprofen", "type": "OTC", "dose_note": "As per label", "rationale": "for pain", "cautions": "", "sources": []},
    ],
    "when_to_see_doctor": ["Fever beyond 3 days"], "knowledge_gaps": "",
}


def make_kb(tmp):
    from reportlab.pdfgen import canvas
    pdfs = tmp / "pdfs"
    for col, text in [("icmr", "Dengue and viral fever: fever with body ache and headache. Test CBC and platelet count."),
                      ("medicines", "Essential medicines list: Paracetamol tablet 500 mg. Amoxicillin capsule. Cetirizine.")]:
        (pdfs / col).mkdir(parents=True, exist_ok=True)
        c = canvas.Canvas(str(pdfs / col / f"{col}.pdf"))
        c.drawString(50, 800, text)
        c.save()
    kb = FakeKB(index_dir=tmp / "index")
    kb.build(pdfs)
    return kb


def test_red_flags():
    assert detect_red_flags("I have crushing chest pain since an hour")
    assert detect_red_flags("i want to end my life")
    assert not detect_red_flags("I don't have chest pain, just a cough")
    assert not detect_red_flags("mild headache and runny nose for 2 days")


def test_chunking():
    assert len(chunk_text("word " * 500, 220, 40)) == 3


def test_kb_and_lookup():
    kb = make_kb(Path(tempfile.mkdtemp()))
    assert set(kb.collections) == {"icmr", "medicines"}
    assert kb.exact_lookup("paracetamol", "medicines")
    assert not kb.exact_lookup("ibuprofen", "medicines")
    assert kb.search("fever body ache", k=2, collection="icmr")


def run_flow(review, profile_extra=None):
    kb = make_kb(Path(tempfile.mkdtemp()))
    profile = {"age": 30, "sex": "male", "chief_complaint": "fever", "symptoms": ["fever", "body ache"],
               "duration": "2 days", "severity": "mild", "allergies": ["ibuprofen"], "current_medications": ["none"],
               "medical_history": ["none"], **(profile_extra or {})}
    intake = FakeLLM([{"reply": "Thanks, preparing your assessment.", "patient_profile": profile,
                       "intake_complete": True, "emergency": False}])
    p = CarePipeline(kb=kb, intake_llm=intake, assessment_llm=FakeLLM([DRAFT]), reviewer_llm=FakeLLM([review]))
    s = p.new_session()
    replies = p.handle(s, "I'm 30, fever and body ache for 2 days, allergic to ibuprofen")
    case = json.loads((config.CASES_DIR / f"{s.case_id}.json").read_text(encoding="utf-8"))
    return s, replies, case


def test_full_flow_ai_review():
    revised = {**DRAFT, "medication_suggestions": DRAFT["medication_suggestions"][:1]}
    review = {"decision": "modified", "confidence": 0.8, "review_notes": ["Removed ibuprofen: allergy"],
              "safety_issues": ["allergy conflict"], "revised_assessment": revised, "patient_note": "Avoid ibuprofen."}
    s, replies, case = run_flow(review)
    assert s.state == "completed" and len(replies) == 2
    assert "Ibuprofen vs allergy 'ibuprofen'" in case["automated_checks"]["allergy_conflicts"][0]
    assert "Ibuprofen" in case["automated_checks"]["not_in_medicines_list"]
    assert "Paracetamol" in replies[1] and "**Ibuprofen**" not in replies[1]
    assert "Approved with changes" in replies[1]


def test_child_meds_hidden():
    review = {"decision": "approved", "revised_assessment": DRAFT, "patient_note": ""}
    _, replies, _ = run_flow(review, {"age": 6})
    assert "**Paracetamol**" not in replies[1] and "children need a doctor" in replies[1]


def test_rejected():
    out = compose_patient_response({}, {"decision": "rejected", "patient_note": "Please see a doctor in person."})
    assert "Not approved" in out and "Please see a doctor in person." in out


def test_emergency_short_circuits():
    p = CarePipeline(kb=FakeKB(index_dir=Path(tempfile.mkdtemp())), intake_llm=FakeLLM([]),
                     assessment_llm=FakeLLM([]), reviewer_llm=FakeLLM([]))
    s = p.new_session()
    r = p.handle(s, "my father has slurred speech and his face is drooping")
    assert s.state == "escalated" and config.EMERGENCY_NUMBER in r[0]



def test_fallback_between_backends():
    import llm as llm_mod

    class Err(Exception):
        def __init__(self, code):
            super().__init__(f"error {code}")
            self.status_code = code

    class FakeBackend(llm_mod.Backend):
        def __init__(self, name, behaviour):
            self.name, self.provider, self.model, self.key, self.behaviour = name, "fake", "m", f"{name}:m", behaviour
            self.calls = 0

        def chat(self, system, user, max_tokens, want_json=False):
            self.calls += 1
            if isinstance(self.behaviour, int):
                raise Err(self.behaviour)
            return self.behaviour

    llm_mod.Backend._cooldown_until.clear()
    llm_mod.Backend._disabled.clear()
    rate_limited, expired, good = FakeBackend("gemini", 429), FakeBackend("groq", 401), FakeBackend("ollama", '{"ok": true}')
    client = llm_mod.LLM.__new__(llm_mod.LLM)
    client.backends, client.last_used = [rate_limited, expired, good], None
    assert client.chat_json("s", "u") == {"ok": True} and client.last_used == "ollama:m"
    assert not rate_limited.available() and not expired.available()   # cooled down / disabled
    client.chat_json("s", "u")
    assert rate_limited.calls == 1 and expired.calls == 1                # skipped on the 2nd call

    bad_json = FakeBackend("a", "not json")
    client.backends = [bad_json, FakeBackend("b", '{"x": 1}')]
    assert client.chat_json("s", "u") == {"x": 1} and bad_json.calls == 2   # retried once, then fell back



class FakeSupabase:
    """Mimics the supabase-py query builder closely enough to test storage.py."""
    def __init__(self):
        self.tables = {"cases": {}, "messages": {}}

    def table(self, name):
        return _FakeQuery(self, name)


class _FakeQuery:
    def __init__(self, db, name):
        self.db, self.name, self.op, self.filters, self.order_key, self.n = db, name, "select", {}, None, None

    def upsert(self, rows, on_conflict=None):
        self.op, self.rows, self.on_conflict = "upsert", rows if isinstance(rows, list) else [rows], on_conflict
        return self

    def select(self, *_):
        return self

    def eq(self, k, v):
        self.filters[k] = v
        return self

    def order(self, k, desc=False):
        self.order_key = (k, desc)
        return self

    def limit(self, n):
        self.n = n
        return self

    def execute(self):
        t = self.db.tables[self.name]
        if self.op == "upsert":
            for r in self.rows:
                key = r["case_id"] if self.name == "cases" else (r["case_id"], r["seq"])
                t[key] = r
            return types.SimpleNamespace(data=self.rows)
        rows = [r for r in t.values() if all(r.get(k) == v for k, v in self.filters.items())]
        if self.order_key:
            rows.sort(key=lambda r: r[self.order_key[0]], reverse=self.order_key[1])
        return types.SimpleNamespace(data=rows[: self.n] if self.n else rows)


import types  # noqa: E402


def test_supabase_storage_every_turn():
    import storage
    fake = FakeSupabase()
    config.STORAGE_BACKEND, storage._client = "supabase", fake
    try:
        intake = FakeLLM([{"reply": "How old are you?", "patient_profile": {"chief_complaint": "cough"},
                           "intake_complete": False, "emergency": False},
                          {"reply": "Any allergies?", "patient_profile": {"age": 40}, "intake_complete": False,
                           "emergency": False}])
        p = CarePipeline(kb=FakeKB(index_dir=Path(tempfile.mkdtemp())), intake_llm=intake,
                         assessment_llm=FakeLLM([]), reviewer_llm=FakeLLM([]))
        s = p.new_session()
        p.handle(s, "I have a cough")
        assert fake.tables["cases"][s.case_id]["status"] == "intake"
        assert len(fake.tables["messages"]) == 2            # user, assistant
        p.handle(s, "I'm 40")
        assert len(fake.tables["messages"]) == 4 and s.saved_messages == 4
        assert storage.load_case(s.case_id)["profile"] == {"chief_complaint": "cough", "age": 40}
        p.handle(s, "now I have chest pain")                 # escalation keeps its status after record_turn
        assert fake.tables["cases"][s.case_id]["status"] == "escalated"
        assert any(c["case_id"] == s.case_id for c in storage.list_cases())

        class Broken:                                       # Supabase down -> local fallback, chat continues
            def table(self, _):
                raise ConnectionError("offline")
        storage._client = Broken()
        s2 = p.new_session()
        p.intake.llm = FakeLLM([{"reply": "ok", "patient_profile": {}, "intake_complete": False, "emergency": False}])
        assert p.handle(s2, "hello") == ["ok"]
        assert (config.CASES_DIR / f"{s2.case_id}.json").exists() and s2.saved_messages == 0
    finally:
        config.STORAGE_BACKEND, storage._client = "local", None



def _dose_case(amount="500-1000 mg", source="S1", typ="OTC", max_daily="4 g in 24 hours"):
    from pipeline import verify_doses
    hits = [{"tag": "S1", "source": "stw_manual_v1.pdf", "page": 50,
             "text": "Adults: Paracetamol 500 mg to 1000 mg every 6 hours, maximum 4 g per day."}]
    a = {"medication_suggestions": [{"name": "Paracetamol", "type": typ, "rationale": "for fever",
                                     "dose": {"amount": amount, "frequency": "every 6 hours if needed",
                                              "max_daily": max_daily, "source": source}}]}
    notes = verify_doses(a, hits)
    return a, notes


def test_dose_verified_against_pdf():
    a, notes = _dose_case()
    d = a["medication_suggestions"][0]["dose"]
    assert d["verified"] and d["source_ref"] == "stw_manual_v1.pdf, page 50" and "verified" in notes[0]


def test_invented_or_unsafe_doses_removed():
    for kwargs in ({"amount": "650 mg"},               # number not in the PDF
                   {"source": "S9"},                  # cites a passage that doesn't exist
                   {"amount": "15 mg/kg"},            # weight-based (child) dose
                   {"typ": "Prescription"},           # never for prescription medicines
                   {"max_daily": ""}):                # must state a maximum
        a, notes = _dose_case(**kwargs)
        assert a["medication_suggestions"][0]["dose"] is None, kwargs
        assert "removed" in notes[0]


def test_dose_shown_only_to_eligible_adults():
    a, _ = _dose_case()
    review = {"decision": "approved", "revised_assessment": a}
    adult = compose_patient_response({"age": 30}, review)
    assert "**Dose:** 500-1000 mg" in adult and "Do not take more than 4 g in 24 hours" in adult
    for profile in ({"age": 15}, {"age": 70}, {"age": 30, "pregnancy_status": "pregnant"},
                    {"age": 30, "medical_history": ["chronic kidney disease"]}, {}):
        out = compose_patient_response(profile, review)
        assert "**Dose:**" not in out, profile


def test_doctor_reviewed_dose_shown_for_child():
    review = {"decision": "approved", "revised_assessment": {"medication_suggestions": [
        {"name": "Paracetamol syrup", "type": "OTC", "rationale": "fever",
         "dose": {"amount": "5 ml (120 mg)", "frequency": "every 6 hours", "max_daily": "4 doses"}}]}}
    assert "**Dose:**" not in compose_patient_response({"age": 6}, review)
    assert "**Dose:** 5 ml (120 mg)" in compose_patient_response({"age": 6}, review, human_reviewed=True)



FORM = {"age": "34", "sex": "female", "pregnancy": "not pregnant", "complaint": "fever and joint pain",
        "duration": "1-3d", "severity": "moderate", "conditions": ["Diabetes"], "conditions_other": "",
        "medications": "metformin", "allergies": ""}


def test_form_to_profile_and_validation():
    from pipeline import form_summary, profile_from_form, validate_form
    p = profile_from_form(FORM)
    assert p["age"] == 34 and p["sex"] == "female" and p["duration"] == "1-3 days"
    assert p["medical_history"] == ["Diabetes"] and p["current_medications"] == ["metformin"] and p["allergies"] == ["none"]
    assert "Main concern: fever and joint pain" in form_summary(p)
    assert validate_form(FORM) is None
    assert validate_form({**FORM, "age": "abc"}) and validate_form({**FORM, "complaint": ""})


def test_form_fast_path_with_stages():
    """Form -> intake says complete straight away -> assessment -> review -> result card, with live stages."""
    review = {"decision": "modified", "review_notes": ["removed ibuprofen"],
              "changes": {"remove_medications": ["Ibuprofen"], "urgency": "routine", "add_warning_signs": ["Rash appears"]}}
    intake = FakeLLM([{"reply": "Thanks, preparing your assessment.", "profile_updates": {"symptoms": ["fever", "joint pain"]},
                       "intake_complete": True, "emergency": False}])
    p = CarePipeline(kb=make_kb(Path(tempfile.mkdtemp())), intake_llm=intake,
                     assessment_llm=FakeLLM([DRAFT]), reviewer_llm=FakeLLM([review]))
    s, events = p.new_session(), []
    p.submit_form(s, FORM, emit=events.append)
    assert [e["stage"] for e in events] == ["intake", "retrieving", "assessing", "reviewing", "finalizing"]
    kinds = [it["kind"] for it in s.last_items]
    assert kinds == ["text", "result"] and s.state == "completed"
    v = s.last_items[1]["view"]
    assert v["urgency"] == "routine" and "Rash appears" in v["warning_signs"]
    assert [m["name"] for m in v["medicines"]["items"]] == ["Paracetamol"]     # reviewer removed ibuprofen
    assert set(s.timings) == {"retrieval", "assessment", "review", "total"}


def test_form_red_flags_only_on_complaint():
    p = CarePipeline(kb=FakeKB(index_dir=Path(tempfile.mkdtemp())), intake_llm=FakeLLM([]),
                     assessment_llm=FakeLLM([]), reviewer_llm=FakeLLM([]))
    s = p.new_session()
    p.submit_form(s, {**FORM, "complaint": "crushing chest pain"})
    assert s.state == "escalated" and s.last_items[0]["kind"] == "emergency"
    # a past heart attack in the history must NOT trigger an emergency
    intake = FakeLLM([{"reply": "Any cough?", "profile_updates": {}, "intake_complete": False, "emergency": False}])
    p2 = CarePipeline(kb=FakeKB(index_dir=Path(tempfile.mkdtemp())), intake_llm=intake,
                      assessment_llm=FakeLLM([]), reviewer_llm=FakeLLM([]))
    s2 = p2.new_session()
    p2.submit_form(s2, {**FORM, "complaint": "sore throat", "conditions_other": "heart attack in 2019", "medications": "aspirin"})
    assert s2.state == "intake" and s2.last_items[0]["text"] == "Any cough?"


def test_apply_review_changes():
    from agents import apply_review_changes
    a = apply_review_changes(DRAFT, {"remove_conditions": ["viral fever"], "remove_doses": ["Paracetamol"],
                                     "edit_cautions": {"paracetamol": "max 4 g/day"}, "add_tests": [{"test": "NS1", "purpose": "dengue"}]})
    assert a["possible_conditions"] == [] and a["suggested_tests"][-1]["test"] == "NS1"
    para = a["medication_suggestions"][0]
    assert para["dose"] is None and para["cautions"] == "max 4 g/day"
    assert DRAFT["possible_conditions"]       # original draft untouched



def test_doctor_first_flow():
    """Human mode: AI pre-check runs, patient gets NOTHING until the doctor approves; then the doctor's answer."""
    from pipeline import doctor_review, doctor_starting_assessment
    from storage import load_case
    config.REVIEW_MODE = "human"
    try:
        review = {"decision": "modified", "review_notes": ["Removed ibuprofen"], "changes": {"remove_medications": ["Ibuprofen"]}}
        intake = FakeLLM([{"reply": "Thanks.", "profile_updates": {}, "intake_complete": True, "emergency": False}])
        p = CarePipeline(kb=make_kb(Path(tempfile.mkdtemp())), intake_llm=intake,
                         assessment_llm=FakeLLM([DRAFT]), reviewer_llm=FakeLLM([review]))
        s = p.new_session()
        p.submit_form(s, FORM)
        assert s.state == "pending_review" and [i["kind"] for i in s.last_items] == ["text", "pending"]
        assert "Paracetamol" not in " ".join(i["text"] for i in s.last_items)      # nothing clinical leaked
        case = load_case(s.case_id)
        assert case["status"] == "pending_review" and "final_response" not in case and case["ai_review"]
        start = doctor_starting_assessment(case)                                     # AI-checked version
        assert [m["name"] for m in start["medication_suggestions"]] == ["Paracetamol"]
        start["medication_suggestions"][0]["dose"] = {"amount": "500 mg", "frequency": "every 6 hours",
                                                      "max_daily": "3 g in 24 hours"}
        case = doctor_review(case, "Dr. Mehta", "modified", start, "Get a dengue test today.")
        assert case["status"] == "human_reviewed" and case["final_view"]["reviewer_label"] == "Dr. Mehta"
        assert "**Dose:** 500 mg" in case["final_response"] and "Get a dengue test today." in case["final_response"]
        assert case["final_view"]["decision_label"] == "Approved with changes"
    finally:
        config.REVIEW_MODE = "ai"


def test_emergency_skips_doctor_queue():
    config.REVIEW_MODE = "human"
    try:
        p = CarePipeline(kb=FakeKB(index_dir=Path(tempfile.mkdtemp())), intake_llm=FakeLLM([]),
                         assessment_llm=FakeLLM([]), reviewer_llm=FakeLLM([]))
        s = p.new_session()
        p.submit_form(s, {**FORM, "complaint": "I can't breathe and my lips are turning blue"})
        assert s.state == "escalated" and s.last_items[0]["kind"] == "emergency"   # immediate, no waiting
    finally:
        config.REVIEW_MODE = "ai"



def test_fastembed_backend_wiring():
    """The real KnowledgeBase.embed() path with fastembed, using a tiny fake model (no download)."""
    import types as _t
    import knowledge_base as kbm

    class FakeTextEmbedding:
        def __init__(self, model_name):
            self.model_name = model_name

        def embed(self, texts, batch_size=32):
            for s in texts:
                yield np.array([len(s), 3.0, 4.0], dtype=np.float32)

    sys.modules["fastembed"] = _t.SimpleNamespace(TextEmbedding=FakeTextEmbedding)
    old = config.EMBED_BACKEND
    config.EMBED_BACKEND = "fastembed"
    try:
        kb = kbm.KnowledgeBase(index_dir=Path(tempfile.mkdtemp()))
        v = kb.embed(["ab", "abcdef"])
        assert v.shape == (2, 3) and kb.model[0] == "fastembed"
        assert np.allclose(np.linalg.norm(v, axis=1), 1.0)        # unit vectors -> cosine similarity
    finally:
        config.EMBED_BACKEND = old
        del sys.modules["fastembed"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("✓", name)