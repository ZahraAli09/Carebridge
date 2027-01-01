"""Doctor console API: login protection and the doctor-first release flow (no API keys needed)."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config  # noqa: E402

config.CASES_DIR = Path(tempfile.mkdtemp()) / "cases"
config.STORAGE_BACKEND = "local"
config.DOCTOR_PASSWORD = "judges-demo-2027"

import pytest  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from test_offline import DRAFT, FORM, FakeKB, FakeLLM  # noqa: E402

from pipeline import CarePipeline  # noqa: E402


@pytest.fixture(autouse=True)
def restore_mode():
    yield
    config.REVIEW_MODE = "ai"        # leave the setting as test_offline.py expects


def make_client(review_mode="human"):
    config.REVIEW_MODE = review_mode
    intake = FakeLLM([{"reply": "Thanks.", "profile_updates": {}, "intake_complete": True, "emergency": False}] * 5)
    review = {"decision": "modified", "review_notes": ["Removed ibuprofen"], "safety_issues": ["NSAID with possible dengue"],
              "changes": {"remove_medications": ["Ibuprofen"]}}
    server.pipeline = CarePipeline(kb=FakeKB(index_dir=Path(tempfile.mkdtemp())), intake_llm=intake,
                                   assessment_llm=FakeLLM([DRAFT] * 5), reviewer_llm=FakeLLM([review] * 5))
    server.sessions.clear()
    return TestClient(server.app)


def submit_patient(client):
    cid = client.post("/api/session").json()["case_id"]
    lines = client.post(f"/api/session/{cid}/form", json=FORM).text.strip().splitlines()
    return cid, lines


def test_doctor_api_requires_login():
    c = make_client()
    assert c.get("/api/doctor/cases").status_code == 401
    assert c.post("/api/doctor/login", json={"password": "wrong-password"}).status_code == 401
    assert c.get("/api/doctor/cases").status_code == 401
    assert c.post("/api/doctor/login", json={"password": "judges-demo-2027"}).status_code == 200
    assert c.get("/api/doctor/cases").status_code == 200
    c.post("/api/doctor/logout")
    assert c.get("/api/doctor/cases").status_code == 401
    assert c.get("/doctor").status_code == 200          # the page itself loads; its data needs login
    home = c.get("/").text                                # start page: one button for each side
    assert 'href="/patient"' in home and 'href="/doctor"' in home and c.get("/demo").text == home
    assert "/doctor" not in c.get("/patient").text       # the patient page never links to the console
    config.DEMO_PAGE = False                              # patient-only site: / is the patient page
    assert c.get("/demo").status_code == 404 and 'id="intakeForm"' in c.get("/").text
    config.DEMO_PAGE = True


def test_patient_waits_until_doctor_approves():
    c = make_client("human")
    cid, lines = submit_patient(c)
    assert '"pending"' in lines[-1] and "Paracetamol" not in lines[-1]
    assert c.get(f"/api/session/{cid}/status").json()["state"] == "pending_review"

    c.post("/api/doctor/login", json={"password": "judges-demo-2027"})
    queue = c.get("/api/doctor/cases").json()["cases"]
    assert queue[0]["case_id"] == cid and queue[0]["status"] == "pending_review" and queue[0]["ai_decision"] == "modified"
    case = c.get(f"/api/doctor/cases/{cid}").json()
    a = case["start_assessment"]
    assert [m["name"] for m in a["medication_suggestions"]] == ["Paracetamol"] and case["ai_review"]["safety_issues"]

    assert c.post(f"/api/doctor/cases/{cid}/review", json={"doctor_name": "", "action": "approve", "assessment": a}).status_code == 422
    r = c.post(f"/api/doctor/cases/{cid}/review", json={"doctor_name": "Dr. Rao", "action": "approve", "assessment": a,
                                                         "patient_note": "Drink plenty of fluids."})
    assert r.json()["decision"] == "approved"
    st = c.get(f"/api/session/{cid}/status").json()
    assert st["state"] == "completed"
    view = st["items"][0]["view"]
    assert view["reviewer_label"] == "Dr. Rao" and view["reviewer_note"] == "Drink plenty of fluids."
    # can't review twice
    assert c.post(f"/api/doctor/cases/{cid}/review", json={"doctor_name": "X", "action": "approve", "assessment": a}).status_code == 409


def test_doctor_edit_and_reject():
    c = make_client("human")
    c.post("/api/doctor/login", json={"password": "judges-demo-2027"})
    cid, _ = submit_patient(c)
    a = c.get(f"/api/doctor/cases/{cid}").json()["start_assessment"]
    a["urgency"] = "urgent"
    pv = c.post(f"/api/doctor/cases/{cid}/preview", json={"doctor_name": "Dr. Rao", "action": "approve", "assessment": a}).json()
    assert pv["decision_label"] == "Approved with changes" and pv["urgency"] == "urgent"
    assert c.get(f"/api/session/{cid}/status").json()["state"] == "pending_review"     # preview sends nothing
    r = c.post(f"/api/doctor/cases/{cid}/review", json={"doctor_name": "Dr. Rao", "action": "approve", "assessment": a})
    assert r.json()["decision"] == "modified"
    cid2, _ = submit_patient(c)
    assert c.post(f"/api/doctor/cases/{cid2}/review", json={"doctor_name": "Dr. Rao", "action": "reject"}).status_code == 422
    c.post(f"/api/doctor/cases/{cid2}/review", json={"doctor_name": "Dr. Rao", "action": "reject",
                                                     "patient_note": "Please visit a clinic today for an examination."})
    v = c.get(f"/api/session/{cid2}/status").json()["items"][0]["view"]
    assert v["decision"] == "rejected" and "visit a clinic" in v["rejected_message"]


def test_ai_mode_still_answers_directly():
    c = make_client("ai")
    _, lines = submit_patient(c)
    assert '"result"' in lines[-1]