# CareBridge — doctor-in-the-loop AI health assessment (MVP)

> ⚠️ **Disclaimer — prototype, not a medical device.** Every AI assessment is held until a reviewer approves
> it in the doctor console (`/doctor`). An AI Reviewer Agent runs first as a safety check and second
> opinion. **In this prototype the reviewer may not be a licensed doctor** (e.g. you or the judges). Do not
> use this with real patients or for real medical decisions. The disclaimer is shown on the start screen
> and in the page footer.

## How it works

```
Patient fills the form (age, gender, pregnancy, main symptom, duration, severity, conditions, medicines, allergies)
   │
   ▼
Red-flag rules (regex, no LLM) on the symptom text ──► emergency? ──► stop + tap-to-call emergency numbers
   │
   ▼
Intake Agent  (1-2 rounds of follow-up questions about the symptom only; never re-asks the form)
   ▼
Retriever     (searches your PDFs: data/pdfs/icmr → diseases, data/pdfs/medicines → drugs)
   ▼
Assessment Agent (draft: possible conditions, tests, guidance, medicines, urgency, with citations [S1]…)
   │   urgency == emergency? ──► stop + escalate
   ▼
Automated checks (allergy conflicts, medicine present in your medicines PDFs?, child/pregnancy/elderly flags)
   ▼
AI Reviewer Agent (safety check / second opinion): approve / modify / reject, sending only a short
                    list of changes that code applies; doses are verified against your PDFs
   ▼
REVIEW_MODE=human (default) → case WAITS in the doctor console (/doctor). The patient sees "waiting for
                    the doctor". The doctor edits / approves / rejects; only then is it released.
REVIEW_MODE=ai    → the AI Reviewer's answer goes straight to the patient (no human step)
Emergencies at any stage → shown to the patient immediately, never queued
   ▼
Composer (deterministic, no LLM): hides all medicines for children <12, pregnant or breastfeeding
patients; never shows prescription drugs; adds the urgency banner, warning signs and disclaimer
   ▼
Patient  +  full audit record in data/cases/<case_id>.json
```

Safety is layered so that no single failure lets unsafe advice through. If the Reviewer fails or
returns invalid output, the case is **rejected** by default.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                    # add your API keys (see below)
```

1. Put your PDFs in place:
   ```
   data/pdfs/icmr/        ← ICMR guidelines / disease PDFs
   data/pdfs/medicines/   ← medicines list / formulary PDFs
   ```
   Any other sub-folder becomes another collection.
2. Build the index (downloads a small embedding model once, about 90 MB):
   ```bash
   python ingest.py
   python ingest.py --search "fever with joint pain"            # check retrieval
   python ingest.py --search "paracetamol" --collection medicines
   ```
   If ingest reports *pages had no text*, the PDF is scanned. OCR it first, e.g.
   `ocrmypdf input.pdf output.pdf`, then re-run ingest. Re-run `ingest.py` whenever you add PDFs.
3. Run everything with **one** command:
   ```bash
   python server.py
   ```
   - Start page: **http://localhost:8000**, with two buttons: **I'm a patient** and **I'm the doctor**
   - Patient page: **http://localhost:8000/patient**
   - Doctor console: **http://localhost:8000/doctor** (password = `DOCTOR_PASSWORD` in `.env`, 8+ characters;
     the console stays locked without it)
   - For a patient-only site, set `DEMO_PAGE=false`: `/` then opens the patient page directly.

## The doctor console (`/doctor`)

- **Waiting** tab: new cases appear automatically (the tab shows a count, and a message pops up when one arrives).
- Each case shows the patient's form and conversation, the **AI safety check** (what it changed and why,
  dose checks), and an editor that starts from the AI-checked version: urgency, summary, explanations,
  advice, medicines **with doses**, tests, warning signs, and a personal note to the patient.
- **Preview and send** shows exactly what the patient will see, then sends it. **Ask patient to visit
  instead** sends only your note (for cases that need an examination).
- The patient's page checks every `PATIENT_POLL_SECONDS` (default 5) and shows the answer, stamped with
  the reviewer's name, as soon as it's sent.
- **Emergencies** tab: patients whose warning signs triggered an immediate emergency message (no review needed).
- **Sent** tab: everything already released, exactly as the patient saw it.
- Security: password login with an HttpOnly cookie (12 h); wrong passwords are slowed down; every doctor API
  call checks the login. Use a long password, and change it after a demo.

### Demo for judges
Submit **one link: `https://<your-app>/`**. The start page has a button for each side.
Give the doctor password separately (e.g. in the submission notes), not on the page.

Deploy once, then give the judges the address and the password. They can open the patient page on a phone,
submit a consultation, and review it themselves at `/doctor` on a laptop, so they see both sides live.

Tests (no API key needed): `pip install pytest reportlab httpx && python -m pytest tests -q`

## Doses

With `DOSE_MODE=adult_otc` (default), an AI-reviewed answer can include a dose only if:
the medicine is OTC; the patient is 18-64, not pregnant/breastfeeding, with no liver/kidney disease;
the dose is copied from a PDF passage it cites, and code confirms the numbers appear in that passage
(`pipeline.verify_doses`); and a maximum daily dose is given. Anything else is removed before the patient sees it.
Doses entered by the reviewer in the doctor console are shown for any patient.
The doctor console lists every dose check (💊). Set `DOSE_MODE=off` to disable AI doses.

## Saving conversations in Supabase

1. Create a project at supabase.com (choose the **Mumbai** region if available, to keep data in India).
2. Open **SQL Editor → New snippet**, paste all of `supabase_schema.sql`, click **Run**. It is safe on a new
   project and on an existing one (it only adds tables/columns and copies old cases across; it never deletes).
   - `cases`: one row per consultation: status, urgency, AI decision, doctor decision, reviewer, times, full record
   - `patient_intake`: the form answers: age, gender, pregnancy, complaint, duration, severity, conditions, medicines, allergies
   - `messages`: every chat message, saved **after every turn** (abandoned chats are kept too)
   - `doctor_reviews`: who reviewed, decision, what was sent, note to patient, internal note, the AI check's verdict
   - views: `review_queue` (waiting cases), `conversation_view` (each chat as text), `case_overview` (everything on one row)
3. In `.env` set `STORAGE_BACKEND=supabase`, `SUPABASE_URL` and `SUPABASE_KEY` (the **service_role / secret**
   key, from Project Settings → API Keys).
4. Run the app and chat. You'll see rows appear in **Table Editor → messages**.

Both tables have Row Level Security on with no policies, so the public `anon` key can't read them.
Only the server-side `service_role` key can. Never put that key in front-end code or commit `.env`.
If Supabase is unreachable, the app saves to `data/cases/` instead and prints a warning, so the chat never breaks.

## LLMs and automatic fallback

`.env` can list several backends (`LLM_1_*`, `LLM_2_*`, …), for example Gemini, Groq and a local Ollama.
Each agent tries them in the order set by `INTAKE_LLMS`, `ASSESSMENT_LLMS` and `REVIEWER_LLMS`:

- **rate limit (429)** → that backend is skipped for `RATE_LIMIT_COOLDOWN_SEC`, next one used
- **expired / wrong key (401/403)** → backend disabled until restart, next one used
- **timeout, server error or invalid JSON** → next one used
- **all fail** → the patient is told to consult a doctor (fails safe)

The terminal prints `[llm] … failed, trying next backend` whenever this happens, and the doctor console
shows which model wrote each draft and review. `PROVIDER=openai` means the OpenAI-compatible request
format only; requests go to whatever `BASE_URL` you set (e.g. Google for Gemini).

## Speed (target: result in under 15 seconds)

The terminal prints `[timing] retrieval … · assessment … · review … · total …` for every case, and
the doctor console shows the same. What makes it fast:

- **The form** collects age, gender, duration, history, medicines and allergies in one step, so the AI
  asks only 1-2 short follow-up rounds instead of 5-8 chat turns.
- **`LLM_n_REASONING_EFFORT=low`** cuts the models' hidden "thinking" time (the single biggest win).
- **JSON mode** (`LLM_n_JSON_MODE`, on by default) avoids slow retries when a model returns broken JSON.
- **The Reviewer sends only its corrections** ("remove ibuprofen", "urgency → urgent"), not a full rewrite.
- **Short outputs**: at most 3 conditions, 3 tests, 4 tips, each under 25 words.
- **The search model loads at start-up**, and each search embeds the query once.
- **Live progress** in the page, so the wait is visible step by step.

Still slow? Check the timing line: if `assessment` is slow, try a faster model for `ASSESSMENT_LLMS`;
if the intake turns are slow, use a Flash-Lite model first in `INTAKE_LLMS`.

## Using a real doctor later

Nothing changes in the code: give the doctor the `/doctor` address and password. To skip the human step
(for example, for load testing), set `REVIEW_MODE=ai`.

## Files

| File | Purpose |
|---|---|
| `server.py` | Web server (FastAPI): patient API, doctor login and doctor API |
| `static/index.html`, `static/app.js` | Patient page |
| `static/doctor.html`, `static/doctor.js`, `static/doctor.css` | Doctor console page |
| `static/result.js`, `static/styles.css`, `static/fonts/` | Shared result card, styles and font |
| `pipeline.py` | Orchestration, retrieval, automated checks |
| `agents.py`, `prompts.py` | Intake, Assessment and Reviewer agents |
| `knowledge_base.py`, `ingest.py` | PDF extraction, chunking, embeddings, hybrid search, exact medicine lookup |
| `safety.py` | Rule-based red-flag detection and emergency messages |
| `composer.py` | Deterministic patient-facing response with hard medicine filters |
| `storage.py`, `supabase_schema.sql` | Saves cases and every message to Supabase (or local JSON) |
| `config.py`, `.env.example` | Settings and disclaimer text |

## Known limitations (be upfront about these in any demo)

- **No licensed doctor in the loop**; the Reviewer is an AI and can share the Assessment Agent's blind spots.
  Using a different model for `REVIEWER_MODEL` helps a little but doesn't solve this.
- Red-flag rules are English keyword patterns with simple negation handling. They will miss things.
- Allergy checks match names only. They don't know drug classes (e.g. penicillin allergy → amoxicillin);
  the Reviewer is prompted to catch these, but that is not guaranteed.
- No drug-interaction database and no patient login. Stored conversations are health data: keep the service key secret.
- Before any real-world use you need a registered medical practitioner reviewing every case, India's Telemedicine
  Practice Guidelines and DPDP Act compliance for health data, and a clinical validation study.