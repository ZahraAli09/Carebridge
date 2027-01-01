"""CareBridge web server: the patient page AND the doctor console, on one address.

    python server.py            -> start page:     http://localhost:8000          (buttons: patient / doctor)
                                   patient page:   http://localhost:8000/patient
                                   doctor console: http://localhost:8000/doctor   (password: DOCTOR_PASSWORD)
    With DEMO_PAGE=false the start page is skipped and / opens the patient page directly.

API
  GET  /api/config                    emergency numbers, disclaimer, review mode
  POST /api/session                   start a consultation           -> {case_id}
  POST /api/session/{id}/form         submit the intake form         -> event stream
  POST /api/session/{id}/message      send a chat reply              -> event stream
  GET  /api/session/{id}/status       has the doctor answered yet?

Doctor API (needs the login cookie from POST /api/doctor/login):
  GET  /api/doctor/cases               case queue      GET  /api/doctor/cases/{id}   one case
  POST /api/doctor/cases/{id}/ai-check run the AI pre-check now
  POST /api/doctor/cases/{id}/review   approve / change / reject -> released to the patient

The two POST endpoints stream newline-delimited JSON events so the page can show live progress:
  {"type":"stage","stage":"assessing","label":"Preparing your assessment…"}
  {"type":"done","state":"completed","items":[{"kind":"text"|"result"|"emergency"|"pending", ...}]}
"""
from __future__ import annotations

import hmac
import json
import queue
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config
from pipeline import (STAGES, CarePipeline, CareSession, doctor_review, doctor_starting_assessment,
                      validate_form)
from storage import list_cases, load_case, record_turn, save_case

STATIC = Path(__file__).resolve().parent / "static"
pipeline: CarePipeline | None = None
sessions: dict[str, CareSession] = {}          # in-memory; conversations are also saved to Supabase/local
SESSION_TTL_SEC = 6 * 3600


@asynccontextmanager
async def lifespan(_app):
    startup()
    yield


def startup():
    global pipeline
    pipeline = CarePipeline()
    t = time.perf_counter()
    pipeline.kb.warm_up()                      # load the embedding model now, not on the first patient
    kb = pipeline.kb
    print(f"[startup] knowledge base: {len(kb.chunks)} passages {kb.collections} · warm-up {time.perf_counter() - t:.1f}s")
    if config.DEMO_PAGE:
        print(f"[startup] start page     http://localhost:{config.PORT}        (buttons for patient and doctor)")
    print(f"[startup] patient page   http://localhost:{config.PORT}/patient")
    print(f"[startup] doctor console http://localhost:{config.PORT}/doctor"
          + ("" if config.DOCTOR_PASSWORD else "   (LOCKED: set DOCTOR_PASSWORD in .env)"))


app = FastAPI(title="CareBridge", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def _get(case_id: str) -> CareSession:
    now = time.time()
    for cid in [c for c, s in sessions.items() if now - getattr(s, "_touched", now) > SESSION_TTL_SEC]:
        sessions.pop(cid, None)
    s = sessions.get(case_id)
    if not s:
        raise HTTPException(404, "Consultation not found or expired. Please start a new one.")
    s._touched = now
    return s


def _stream(s: CareSession, work):
    """Run `work(emit)` in a thread and stream its progress events, then a final 'done' event."""
    q: queue.Queue = queue.Queue()

    def run():
        try:
            work(q.put)
        except Exception as e:  # pipeline already catches most errors; this is a last resort
            q.put({"type": "error", "message": f"{type(e).__name__}: {e}"})
        finally:
            q.put({"type": "done", "state": s.state, "items": s.last_items})
            q.put(None)

    threading.Thread(target=run, daemon=True).start()

    def gen():
        while (event := q.get()) is not None:
            yield json.dumps(event, ensure_ascii=False, default=str) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class FormIn(BaseModel):
    age: str | int
    sex: str
    pregnancy: str | None = None
    complaint: str
    duration: str
    severity: str | None = None
    conditions: list[str] = []
    conditions_other: str = ""
    medications: str = ""
    allergies: str = ""


class MessageIn(BaseModel):
    text: str


@app.get("/")
def home():
    """Start page with two buttons (patient / doctor). With DEMO_PAGE=false it goes straight to the patient page."""
    return FileResponse(STATIC / ("demo.html" if config.DEMO_PAGE else "index.html"))


@app.get("/patient")
def patient_page():
    return FileResponse(STATIC / "index.html")


@app.get("/api/config")
def get_config():
    return {"emergency": config.EMERGENCY_NUMBER, "ambulance": config.AMBULANCE_NUMBER,
            "mental_health": config.MENTAL_HEALTH_LINE, "review_mode": config.REVIEW_MODE,
            "reviewer_label": config.REVIEWER_LABEL, "disclaimer_short": config.DISCLAIMER_SHORT,
            "disclaimer_full": config.DISCLAIMER_FULL, "kb_ready": pipeline.kb.ready if pipeline else False,
            "poll_seconds": config.PATIENT_POLL_SECONDS, "stage_labels": STAGES}


@app.post("/api/session")
def new_session():
    s = pipeline.new_session()
    s._touched = time.time()
    sessions[s.case_id] = s
    return {"case_id": s.case_id}


@app.post("/api/session/{case_id}/form")
def submit_form(case_id: str, form: FormIn):
    s = _get(case_id)
    if s.state != "form":
        raise HTTPException(409, "The form for this consultation was already submitted.")
    data = form.model_dump()
    data["age"] = str(data["age"])
    if err := validate_form(data):
        return JSONResponse({"error": err}, status_code=422)
    return _stream(s, lambda emit: pipeline.submit_form(s, data, emit=emit))


@app.post("/api/session/{case_id}/message")
def send_message(case_id: str, msg: MessageIn):
    s = _get(case_id)
    text = msg.text.strip()
    if not text:
        raise HTTPException(422, "Empty message")
    if len(text) > 2000:
        text = text[:2000]
    return _stream(s, lambda emit: pipeline.handle(s, text, emit=emit))


@app.get("/api/session/{case_id}/status")
def status(case_id: str):
    s = sessions.get(case_id)
    if s and s.state != "pending_review":
        return {"state": s.state}
    case = load_case(case_id)
    if not case:
        raise HTTPException(404, "Consultation not found.")
    if case.get("final_response") and case.get("status") == "human_reviewed":
        view = case.get("final_view")
        if s:
            s.state, s.view = "completed", view
            s.messages.append({"role": "assistant", "content": case["final_response"]})
            record_turn(s)
        return {"state": "completed", "items": [{"kind": "result", "text": case["final_response"], "view": view}]}
    return {"state": "pending_review" if case.get("status") == "pending_review" else case.get("status", "unknown")}


# =====================================================================================
# Doctor console
# =====================================================================================
DOCTOR_COOKIE = "cb_doctor"
_doctor_tokens: dict[str, float] = {}      # token -> expiry time (cleared when the server restarts)
ASSESSMENT_LIST_KEYS = ("possible_conditions", "suggested_tests", "guidance", "medication_suggestions",
                        "when_to_see_doctor", "red_flags")


def require_doctor(request: Request) -> None:
    token = request.cookies.get(DOCTOR_COOKIE, "")
    expiry = _doctor_tokens.get(token)
    if not expiry or expiry < time.time():
        _doctor_tokens.pop(token, None)
        raise HTTPException(401, "Please sign in to the doctor console.")


class LoginIn(BaseModel):
    password: str


class ReviewIn(BaseModel):
    doctor_name: str
    action: str                      # "approve" or "reject"
    assessment: dict = {}
    patient_note: str = ""
    notes: str = ""


@app.get("/demo")
def demo_page():
    if not config.DEMO_PAGE:
        raise HTTPException(404, "Not Found")
    return FileResponse(STATIC / "demo.html")


@app.get("/doctor")
def doctor_page():
    return FileResponse(STATIC / "doctor.html")


@app.post("/api/doctor/login")
def doctor_login(body: LoginIn, request: Request, response: Response):
    if not config.DOCTOR_PASSWORD:
        raise HTTPException(503, "The doctor console is locked: set DOCTOR_PASSWORD (8+ characters) on the server.")
    if not hmac.compare_digest(body.password.encode(), config.DOCTOR_PASSWORD.encode()):
        time.sleep(1.5)                         # slows down password guessing
        raise HTTPException(401, "Wrong password.")
    token = secrets.token_urlsafe(32)
    _doctor_tokens[token] = time.time() + config.DOCTOR_SESSION_HOURS * 3600
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(DOCTOR_COOKIE, token, httponly=True, samesite="strict", secure=https,
                        max_age=config.DOCTOR_SESSION_HOURS * 3600)
    return {"ok": True}


@app.post("/api/doctor/logout")
def doctor_logout(request: Request, response: Response):
    _doctor_tokens.pop(request.cookies.get(DOCTOR_COOKIE, ""), None)
    response.delete_cookie(DOCTOR_COOKIE)
    return {"ok": True}


def _summary(c: dict) -> dict:
    p = c.get("profile") or {}
    start = doctor_starting_assessment(c) if c.get("draft_assessment") else {}
    return {"case_id": c["case_id"], "status": c.get("status"), "complaint": p.get("chief_complaint"),
            "age": p.get("age"), "sex": p.get("sex"), "created_at": c.get("created_at"), "updated_at": c.get("updated_at"),
            "urgency": start.get("urgency"), "ai_decision": (c.get("ai_review") or {}).get("decision"),
            "red_flags": [f.get("reason") for f in c.get("red_flags") or []],
            "reviewer": (c.get("human_review") or {}).get("reviewer")}


@app.get("/api/doctor/me", dependencies=[Depends(require_doctor)])
def doctor_me():
    return {"ok": True, "review_mode": config.REVIEW_MODE}


@app.get("/api/doctor/cases", dependencies=[Depends(require_doctor)])
def doctor_cases():
    return {"cases": [_summary(c) for c in list_cases(limit=200)]}


@app.get("/api/doctor/cases/{case_id}", dependencies=[Depends(require_doctor)])
def doctor_case(case_id: str):
    c = load_case(case_id)
    if not c:
        raise HTTPException(404, "Case not found.")
    review = c.get("ai_review") or {}
    return {
        "summary": _summary(c), "profile": c.get("profile") or {}, "transcript": c.get("transcript") or [],
        "sources": [{k: h.get(k) for k in ("tag", "collection", "source", "page", "score")} | {"text": (h.get("text") or "")[:700]}
                    for h in c.get("retrieved_sources") or []],
        "checks": c.get("automated_checks") or {},
        "ai_review": {k: review.get(k) for k in ("decision", "confidence", "review_notes", "safety_issues", "patient_note")}
        if review else None,
        "dose_checks": c.get("dose_checks") or [],
        "start_assessment": doctor_starting_assessment(c) if c.get("draft_assessment") else None,
        "human_review": c.get("human_review"), "final_view": c.get("final_view"),
        "timings": c.get("timings"), "models_used": c.get("models_used"),
    }


@app.post("/api/doctor/cases/{case_id}/ai-check", dependencies=[Depends(require_doctor)])
def doctor_ai_check(case_id: str):
    c = load_case(case_id)
    if not c or not c.get("draft_assessment"):
        raise HTTPException(404, "No assessment to check for this case.")
    pipeline.ai_review_existing_case(case_id)
    return doctor_case(case_id)


def _clean_assessment(a: dict) -> dict:
    """Keep only the fields the patient page understands, with the right types."""
    out = {"urgency": a.get("urgency") if a.get("urgency") in ("emergency", "urgent", "routine", "self_care") else "routine",
           "summary": str(a.get("summary") or "")[:2000]}
    for key in ASSESSMENT_LIST_KEYS:
        items = a.get(key) or []
        out[key] = [x for x in items if isinstance(x, (dict, str)) and x][:12] if isinstance(items, list) else []
    for m in out["medication_suggestions"]:
        if isinstance(m, dict) and isinstance(m.get("dose"), dict) and not str(m["dose"].get("amount", "")).strip():
            m["dose"] = None
    return out


def _decision_for(case: dict, assessment: dict) -> str:
    """'approved' if the doctor sent the AI-checked version unchanged, otherwise 'modified'."""
    start = _clean_assessment(doctor_starting_assessment(case))
    return "approved" if json.dumps(assessment, sort_keys=True) == json.dumps(start, sort_keys=True) else "modified"


@app.post("/api/doctor/cases/{case_id}/preview", dependencies=[Depends(require_doctor)])
def doctor_preview(case_id: str, body: ReviewIn):
    """Exactly what the patient would see if the doctor sent this now (nothing is saved)."""
    c = load_case(case_id)
    if not c:
        raise HTTPException(404, "Case not found.")
    from composer import build_patient_view
    if body.action == "reject":
        human = {"decision": "rejected", "patient_note": body.patient_note.strip()}
    else:
        assessment = _clean_assessment(body.assessment)
        human = {"decision": _decision_for(c, assessment), "revised_assessment": assessment,
                 "patient_note": body.patient_note.strip()}
    return build_patient_view(c.get("profile") or {}, human,
                              reviewer_label=body.doctor_name.strip() or "Reviewing doctor", human_reviewed=True)


@app.post("/api/doctor/cases/{case_id}/review", dependencies=[Depends(require_doctor)])
def doctor_submit(case_id: str, body: ReviewIn):
    c = load_case(case_id)
    if not c or not c.get("draft_assessment"):
        raise HTTPException(404, "Case not found.")
    if c.get("status") != "pending_review":
        raise HTTPException(409, f"This case is '{c.get('status')}', not waiting for review.")
    if not body.doctor_name.strip():
        raise HTTPException(422, "Enter your name before sending.")
    if body.action == "reject":
        if not body.patient_note.strip():
            raise HTTPException(422, "Tell the patient what to do instead (note to patient).")
        decision, assessment = "rejected", {}
    else:
        assessment = _clean_assessment(body.assessment)
        decision = _decision_for(c, assessment)
    c = doctor_review(c, body.doctor_name, decision, assessment, body.patient_note, body.notes)
    save_case(c)
    return {"ok": True, "status": c["status"], "decision": decision}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=config.HOST, port=config.PORT)