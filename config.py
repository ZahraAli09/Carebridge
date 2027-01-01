"""Central configuration. Everything can be overridden with environment variables (.env)."""
import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # dotenv is optional
    pass

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
PDF_DIR = Path(os.getenv("PDF_DIR", DATA_DIR / "pdfs"))      # one sub-folder per collection
INDEX_DIR = Path(os.getenv("INDEX_DIR", DATA_DIR / "index"))
CASES_DIR = Path(os.getenv("CASES_DIR", DATA_DIR / "cases"))

# ---------- LLM backends (with automatic fallback) ----------
# Define up to 9 backends as LLM_1_*, LLM_2_*, ... Each needs PROVIDER and MODEL; KEY and BASE_URL as required.
#   PROVIDER: "anthropic" or "openai" (= any OpenAI-compatible API: Gemini, Groq, Ollama, OpenAI, ...)
# Each agent tries its backends in order and moves to the next one on rate limits, expired keys,
# outages or invalid JSON.
LLM_BACKENDS: dict[str, dict] = {}
for _n in range(1, 10):
    _provider = os.getenv(f"LLM_{_n}_PROVIDER")
    if _provider:
        LLM_BACKENDS[str(_n)] = {
            "name": os.getenv(f"LLM_{_n}_NAME", f"llm{_n}"),
            "provider": _provider.lower(),
            "model": os.getenv(f"LLM_{_n}_MODEL", ""),
            "api_key": os.getenv(f"LLM_{_n}_API_KEY") or None,
            "base_url": os.getenv(f"LLM_{_n}_BASE_URL") or None,
            # speed: "low" thinking for Gemini 3 / Groq GPT-OSS ("none" for Gemini 2.5); blank = provider default
            "reasoning_effort": os.getenv(f"LLM_{_n}_REASONING_EFFORT", "").strip() or None,
            # ask the provider for guaranteed-JSON output (fewer retries); auto-disabled if unsupported
            "json_mode": os.getenv(f"LLM_{_n}_JSON_MODE", "true").lower() != "false",
        }
if not LLM_BACKENDS and os.getenv("LLM_PROVIDER"):  # old single-provider style .env still works
    LLM_BACKENDS["1"] = {"name": "llm1", "provider": os.getenv("LLM_PROVIDER").lower(),
                         "model": os.getenv("LLM_MODEL", ""), "api_key": os.getenv("LLM_API_KEY"),
                         "base_url": os.getenv("LLM_BASE_URL") or None}


def backends_for(agent: str) -> list[dict]:
    """Ordered backends for an agent, e.g. REVIEWER_LLMS=2,1 -> try backend 2 first, then 1."""
    order = os.getenv(f"{agent.upper()}_LLMS", ",".join(LLM_BACKENDS))
    chosen = [LLM_BACKENDS[k.strip()] for k in order.split(",") if k.strip() in LLM_BACKENDS]
    if not chosen:
        raise RuntimeError("No LLM configured. Set LLM_1_PROVIDER / LLM_1_MODEL / LLM_1_API_KEY in .env")
    return chosen


RATE_LIMIT_COOLDOWN_SEC = int(os.getenv("RATE_LIMIT_COOLDOWN_SEC", 60))

# ---------- Retrieval ----------
EMBED_MODEL = os.getenv("EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
EMBED_BACKEND = os.getenv("EMBED_BACKEND", "fastembed").lower()   # "fastembed" (light) or "sentence-transformers"
DISEASE_COLLECTION = os.getenv("DISEASE_COLLECTION", "icmr")       # = sub-folder name in data/pdfs
MEDICINE_COLLECTION = os.getenv("MEDICINE_COLLECTION", "medicines")
CHUNK_WORDS = int(os.getenv("CHUNK_WORDS", 220))
CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", 40))
TOP_K_DISEASE = int(os.getenv("TOP_K_DISEASE", 6))
TOP_K_MEDICINE = int(os.getenv("TOP_K_MEDICINE", 4))

# ---------- Doses ----------
# "adult_otc": AI-reviewed answers may show doses for OTC medicines to adults 18-64 (not pregnant,
#              no liver/kidney disease), only when the dose is verified against your PDFs.
# "off":       never show doses unless a human doctor reviewed the case.
DOSE_MODE = os.getenv("DOSE_MODE", "adult_otc").lower()

# ---------- Storage ----------
# "supabase" (recommended) or "local" (JSON files in data/cases/)
STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "local").lower()
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")  # service_role key: server-side only, never put it in a browser/app
SUPABASE_CASES_TABLE = os.getenv("SUPABASE_CASES_TABLE", "cases")
SUPABASE_MESSAGES_TABLE = os.getenv("SUPABASE_MESSAGES_TABLE", "messages")

# ---------- Web server ----------
HOST = os.getenv("HOST", "127.0.0.1")   # use 0.0.0.0 to open it to other devices on your network
PORT = int(os.getenv("PORT", 8000))

# ---------- Doctor console (staff only, at /doctor) ----------
# One shared password for whoever acts as the doctor (you, a doctor, or judges in a demo).
# REVIEW_CONSOLE_PASSWORD is still accepted as the old name.
DOCTOR_PASSWORD = os.getenv("DOCTOR_PASSWORD") or os.getenv("REVIEW_CONSOLE_PASSWORD", "")
if DOCTOR_PASSWORD and len(DOCTOR_PASSWORD) < 8:
    DOCTOR_PASSWORD = ""   # too short to be safe -> console stays locked
DOCTOR_SESSION_HOURS = int(os.getenv("DOCTOR_SESSION_HOURS", 12))
# Start page at / with two buttons ("I'm a patient" / "I'm the doctor"), also at /demo.
# Set DEMO_PAGE=false for a patient-only site: / then opens the patient page directly.
DEMO_PAGE = os.getenv("DEMO_PAGE", "true").lower() != "false"

# ---------- Workflow ----------
# REVIEW_MODE = "human" (default) -> nothing reaches the patient until a doctor approves it in /doctor.
#                                    The AI Reviewer still runs first as a safety pre-check / second opinion.
# REVIEW_MODE = "ai"              -> the AI Reviewer's approved answer goes straight to the patient.
# Emergencies are ALWAYS shown to the patient immediately, in both modes.
REVIEW_MODE = os.getenv("REVIEW_MODE", "human").lower()
AI_PRECHECK = os.getenv("AI_PRECHECK", "true").lower() != "false"   # human mode: run the AI reviewer first
PATIENT_POLL_SECONDS = int(os.getenv("PATIENT_POLL_SECONDS", 5))     # how often the patient page checks
MAX_INTAKE_TURNS = int(os.getenv("MAX_INTAKE_TURNS", 3))   # follow-up rounds after the form

# ---------- Emergency contacts (India defaults; change for your country) ----------
EMERGENCY_NUMBER = os.getenv("EMERGENCY_NUMBER", "999")
AMBULANCE_NUMBER = os.getenv("AMBULANCE_NUMBER", "998")
MENTAL_HEALTH_LINE = os.getenv("800 HOPE (800 4673), call or WhatsApp")

REVIEWER_LABEL = (
    "AI Reviewer Agent (stand-in for a doctor - NOT a licensed physician)"
    if REVIEW_MODE == "ai" else "Reviewing doctor"
)

if REVIEW_MODE == "human":
    _REVIEW_SHORT = ("Every answer is approved by a reviewer in the doctor console before you see it; in this "
                     "prototype the reviewer may not be a licensed doctor.")
    _REVIEW_POINT = ("- **A reviewer approves every answer before you see it.** An AI prepares the assessment and an "
                     "AI safety check runs first, then a reviewer signs in to the doctor console to approve, change or "
                     "reject it. In this prototype the reviewer may not be a licensed doctor.")
else:
    _REVIEW_SHORT = ("No real doctor reviews these answers: a second AI agent (the Reviewer Agent) plays the "
                     "doctor's role.")
    _REVIEW_POINT = ("- **No real doctor checks these answers.** A second AI agent (the Reviewer Agent) plays the "
                     "doctor's role, and AI checking AI can still be wrong.")

DISCLAIMER_SHORT = (
    f"CareBridge is for common, minor health problems. This version is a prototype. {_REVIEW_SHORT} "
    f"Confirm any medicine and dose with a pharmacist or doctor. In an emergency call "
    f"{EMERGENCY_NUMBER} / {AMBULANCE_NUMBER}."
)

DISCLAIMER_FULL = f"""
- **CareBridge is for common, minor health problems** (such as fevers, colds, stomach upsets or mild aches), so you can get reliable guidance without visiting a clinic for something small. It is not for serious, long-lasting or worsening problems, which need an in-person examination.
- **This version is a prototype** being tested before launch. Its answers are preliminary guidance, not a diagnosis, and shouldn't yet be relied on for real health decisions.
{_REVIEW_POINT}
- **Medicines and doses** are suggestions to discuss with a doctor or pharmacist. Check the pack, and don't stop medicines a doctor prescribed.
- **Emergency?** Call **{EMERGENCY_NUMBER}** or **{AMBULANCE_NUMBER}** (ambulance), or go to the nearest hospital. Warning signs are shown to you immediately, without waiting for review. Mental-health support: **{MENTAL_HEALTH_LINE}**.
"""