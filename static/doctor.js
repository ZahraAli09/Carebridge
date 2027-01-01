"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const el = cbEl;   // from result.js
const D = { cfg: {}, cases: [], filter: "waiting", selected: null, detail: null, edit: null, lastWaiting: null, timer: null };

const STATUS_LABEL = {
  pending_review: "Waiting for review", human_reviewed: "Sent by doctor", ai_reviewed: "Sent by AI (AI mode)",
  escalated: "Emergency", intake: "Patient still answering", error: "Error",
};
const URGENCY = {
  emergency: ["Emergency", "var(--t-emergency)"], urgent: ["Within 24 hours", "var(--t-urgent)"],
  routine: ["In the next few days", "var(--t-routine)"], self_care: ["Home care", "var(--t-self)"],
};

/* ---------- helpers ---------- */
async function api(path, opts = {}) {
  const r = await fetch(path, { credentials: "same-origin", headers: { "Content-Type": "application/json" }, ...opts });
  if (r.status === 401 && !path.endsWith("/login")) { showLogin(); throw new Error("Signed out"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || data.error || `Server error ${r.status}`);
  return data;
}
function ago(iso) {
  if (!iso) return "";
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString();
}
function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(t._h);
  t._h = setTimeout(() => (t.hidden = true), 3500);
}
function pill(text, cls) { return el("span", `pill ${cls}`, text); }
function store(key, value) { try { localStorage.setItem(key, value); } catch { /* private mode */ } }
function recall(key) { try { return localStorage.getItem(key) || ""; } catch { return ""; } }
const list = v => (Array.isArray(v) ? v : v ? [v] : []);

/* ---------- start ---------- */
async function init() {
  try { D.cfg = await (await fetch("/api/config")).json(); } catch { D.cfg = { emergency: "112", ambulance: "108" }; }
  $("#loginForm").addEventListener("submit", login);
  $("#signOut").addEventListener("click", async () => { await api("/api/doctor/logout", { method: "POST" }).catch(() => {}); showLogin(); });
  document.querySelectorAll(".queue-tabs button").forEach(b => b.addEventListener("click", () => {
    D.filter = b.dataset.filter;
    document.querySelectorAll(".queue-tabs button").forEach(x => x.setAttribute("aria-selected", String(x === b)));
    renderQueue();
  }));
  $("#previewBack").addEventListener("click", () => $("#previewDialog").close());
  $("#previewSend").addEventListener("click", () => sendReview("approve"));
  try { await api("/api/doctor/me"); showConsole(); } catch { showLogin(); }
}

function showLogin() {
  clearInterval(D.timer);
  $("#consoleApp").hidden = true;
  $("#signOut").hidden = true;
  $("#login").hidden = false;
  $("#password").value = "";
  $("#password").focus();
}

async function login(e) {
  e.preventDefault();
  $("#loginBtn").disabled = true;
  $("#loginError").textContent = "";
  try {
    await api("/api/doctor/login", { method: "POST", body: JSON.stringify({ password: $("#password").value }) });
    showConsole();
  } catch (err) {
    $("#loginError").textContent = err.message;
  }
  $("#loginBtn").disabled = false;
}

function showConsole() {
  $("#login").hidden = true;
  $("#consoleApp").hidden = false;
  $("#signOut").hidden = false;
  if (D.cfg.review_mode === "ai") {
    $("#modeNote").hidden = false;
    $("#modeNote").textContent = "AI mode is on: patients get the AI-reviewed answer straight away, so cases here are for checking only. Set REVIEW_MODE=human to review before sending.";
  }
  loadQueue();
  clearInterval(D.timer);
  D.timer = setInterval(loadQueue, 6000);
}

/* ---------- queue ---------- */
function inFilter(c) {
  if (D.filter === "waiting") return c.status === "pending_review";
  if (D.filter === "done") return c.status === "human_reviewed" || c.status === "ai_reviewed";
  if (D.filter === "emergency") return c.status === "escalated";
  return true;
}

async function loadQueue() {
  try {
    D.cases = (await api("/api/doctor/cases")).cases;
  } catch { return; }
  const waiting = D.cases.filter(c => c.status === "pending_review").length;
  if (D.lastWaiting !== null && waiting > D.lastWaiting) toast("New case waiting for review");
  D.lastWaiting = waiting;
  document.title = waiting ? `(${waiting}) Doctor console — CareBridge` : "Doctor console — CareBridge";
  renderQueue();
}

function renderQueue() {
  const counts = {
    waiting: D.cases.filter(c => c.status === "pending_review").length,
    emergency: D.cases.filter(c => c.status === "escalated").length,
  };
  for (const [k, n] of Object.entries(counts)) {
    const badge = $(`[data-count="${k}"]`);
    badge.textContent = n;
    badge.classList.toggle("hot", k === "waiting" && n > 0);
  }
  const shown = D.cases.filter(inFilter);
  const ul = $("#caseList");
  ul.replaceChildren(...shown.map(c => {
    const li = el("li");
    const b = el("button");
    b.type = "button";
    if (c.case_id === D.selected) b.setAttribute("aria-current", "true");
    b.append(el("span", "case-title", c.complaint || "No complaint recorded yet"));
    b.append(pill(STATUS_LABEL[c.status] || c.status, c.status));
    const who = [c.age != null ? `${c.age} y` : null, c.sex].filter(Boolean).join(", ");
    b.append(el("span", "case-meta", [who, ago(c.created_at || c.updated_at)].filter(Boolean).join(", ")));
    b.addEventListener("click", () => openCase(c.case_id));
    li.append(b);
    return li;
  }));
  const empty = $("#queueEmpty");
  empty.hidden = shown.length > 0;
  empty.textContent = D.filter === "waiting"
    ? "No patients are waiting. New cases appear here automatically."
    : "No cases here yet.";
}

/* ---------- one case ---------- */
async function openCase(id, keepEdits = false) {
  D.selected = id;
  renderQueue();
  try {
    D.detail = await api(`/api/doctor/cases/${id}`);
  } catch (err) {
    $("#caseView").replaceChildren(el("p", "form-error", err.message));
    return;
  }
  if (!keepEdits) D.edit = D.detail.start_assessment ? prepareEdit(D.detail.start_assessment) : null;
  renderCase();
}

function prepareEdit(a) {
  const e = structuredClone(a);
  const seen = new Set();
  e.warnings = [...list(e.when_to_see_doctor), ...list(e.red_flags)].filter(w => {
    const k = String(w).toLowerCase();
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  });
  e.possible_conditions = list(e.possible_conditions).filter(x => typeof x === "object");
  e.suggested_tests = list(e.suggested_tests).map(t => (typeof t === "object" ? t : { test: String(t), purpose: "" }));
  e.guidance = list(e.guidance).map(String);
  e.medication_suggestions = list(e.medication_suggestions).filter(x => typeof x === "object");
  e.medication_suggestions.forEach(m => { if (!m.dose || typeof m.dose !== "object") m.dose = { amount: "", frequency: "", max_daily: "", duration: "" }; });
  e.urgency = e.urgency || "routine";
  e.summary = e.summary || "";
  return e;
}

function editedAssessment() {
  const e = D.edit;
  return {
    urgency: e.urgency, summary: e.summary,
    possible_conditions: e.possible_conditions.filter(c => c.name?.trim()),
    suggested_tests: e.suggested_tests.filter(t => t.test?.trim()),
    guidance: e.guidance.filter(g => g.trim()),
    medication_suggestions: e.medication_suggestions.filter(m => m.name?.trim()).map(m => ({
      ...m, dose: m.dose && m.dose.amount?.trim() ? m.dose : null,
    })),
    when_to_see_doctor: e.warnings.filter(w => String(w).trim()),
    red_flags: [],
  };
}

function renderCase() {
  const d = D.detail, s = d.summary, p = d.profile;
  const view = $("#caseView");
  const parts = [];

  const head = el("div", "case-head");
  head.append(el("h2", "", s.complaint || "Consultation in progress"));
  head.append(pill(STATUS_LABEL[s.status] || s.status, s.status));
  if (s.urgency && URGENCY[s.urgency]) head.append(pill(URGENCY[s.urgency][0], `u-${s.urgency}`));
  head.append(el("p", "meta", `Received ${ago(s.created_at)}. Case ${s.case_id}.`));
  parts.push(head);

  if (s.status === "escalated") {
    const a = el("div", "panel alert");
    a.append(el("h3", "", "Emergency: the patient was told to get help immediately"));
    a.append(el("p", "", `Warning sign: ${s.red_flags.join("; ") || "detected"}. The patient was shown ${D.cfg.emergency} / ${D.cfg.ambulance} straight away, without waiting for review.`));
    parts.push(a);
  }

  // patient facts
  const pp = el("div", "panel");
  pp.append(el("h3", "", "Patient"));
  const dl = el("dl", "facts");
  const fact = (k, v) => { if (v === undefined || v === null || v === "" || (Array.isArray(v) && !v.length)) return; const w = el("div"); w.append(el("dt", "", k), el("dd", "", Array.isArray(v) ? v.join(", ") : String(v))); dl.append(w); };
  fact("Age", p.age); fact("Gender", p.sex);
  if (p.sex === "female") fact("Pregnancy", p.pregnancy_status);
  fact("Main concern", p.chief_complaint); fact("For", p.duration); fact("Severity", p.severity);
  fact("Symptoms", p.symptoms); fact("Conditions", p.medical_history); fact("Medicines", p.current_medications);
  fact("Allergies", p.allergies); fact("Other notes", p.other_notes);
  pp.append(dl);
  if (d.transcript.length) {
    const det = el("details");
    det.append(el("summary", "", `Conversation (${d.transcript.length} messages)`));
    const t = el("div", "transcript");
    d.transcript.forEach(m => { const q = el("p", m.role); q.append(el("b", "", m.role === "user" ? "Patient" : "Assistant"), document.createTextNode(m.content)); t.append(q); });
    det.append(t);
    pp.append(det);
  }
  parts.push(pp);

  if (d.start_assessment) parts.push(secondOpinionPanel(d));

  if (s.status === "pending_review") parts.push(editorPanel());
  else if (d.final_view) {
    const done = el("div", "panel");
    const hr = d.human_review;
    done.append(el("h3", "", hr ? `Sent to the patient by ${hr.reviewer}` : "Sent to the patient by the AI (AI mode)"));
    if (hr?.notes) done.append(el("p", "small", `Internal note: ${hr.notes}`));
    done.append(el("p", "small", "This is what the patient sees:"));
    done.append(buildResultCard(d.final_view, D.cfg));
    parts.push(done);
  }

  if (d.sources.length || Object.keys(d.checks).length) parts.push(evidencePanel(d));
  view.replaceChildren(...parts);
  view.scrollIntoView({ block: "start", behavior: "smooth" });
}

function secondOpinionPanel(d) {
  const panel = el("div", "panel second");
  panel.append(el("h3", "", "AI safety check (second opinion)"));
  const r = d.ai_review;
  if (!r) {
    panel.append(el("p", "", "The AI safety check hasn't run for this case."));
    if (d.summary.status === "pending_review") {
      const b = el("button", "btn-quiet", "Run AI safety check");
      b.type = "button";
      b.addEventListener("click", async () => {
        b.disabled = true; b.textContent = "Checking…";
        try { D.detail = await api(`/api/doctor/cases/${d.summary.case_id}/ai-check`, { method: "POST" }); D.edit = prepareEdit(D.detail.start_assessment); renderCase(); }
        catch (err) { toast(err.message); b.disabled = false; b.textContent = "Run AI safety check"; }
      });
      panel.append(b);
    }
    return panel;
  }
  const top = el("div", "ai-decision");
  const label = { approved: "No changes needed", modified: "Made changes", rejected: "Recommends an in-person visit" }[r.decision] || r.decision;
  top.append(pill(label, r.decision === "rejected" ? "escalated" : r.decision === "modified" ? "pending_review" : "human_reviewed"));
  if (r.confidence != null) top.append(el("span", "small", `Confidence ${Math.round(r.confidence * 100)}%`));
  panel.append(top);
  list(r.safety_issues).forEach(x => panel.append(el("div", "issue", `⚠ ${x}`)));
  if (list(r.review_notes).length) {
    const ul = el("ul");
    list(r.review_notes).forEach(n => ul.append(el("li", "", n)));
    panel.append(ul);
  }
  list(d.dose_checks).forEach(x => panel.append(el("p", "small", `💊 ${x}`)));
  if (r.decision === "rejected" && r.patient_note) panel.append(el("p", "small", `Suggested note to patient: ${r.patient_note}`));
  if (d.summary.status === "pending_review") panel.append(el("p", "small", "The editor below starts from the AI-checked version. You decide what is sent."));
  return panel;
}

/* ---------- editor ---------- */
function input(value, onInput, attrs = {}) {
  const i = el(attrs.multiline ? "textarea" : "input");
  if (!attrs.multiline) i.type = "text";
  if (attrs.multiline) i.rows = attrs.rows || 2;
  i.value = value ?? "";
  if (attrs.placeholder) i.placeholder = attrs.placeholder;
  if (attrs.label) i.setAttribute("aria-label", attrs.label);
  i.addEventListener("input", () => onInput(i.value));
  return i;
}
function select(value, options, onChange, label) {
  const s = el("select");
  options.forEach(([v, t]) => { const o = el("option", "", t); o.value = v; if (v === value) o.selected = true; s.append(o); });
  s.setAttribute("aria-label", label);
  s.addEventListener("change", () => onChange(s.value));
  return s;
}
function removeBtn(onClick, what) {
  const b = el("button", "remove", "×");
  b.type = "button";
  b.setAttribute("aria-label", `Remove ${what}`);
  b.addEventListener("click", onClick);
  return b;
}
function addBtn(text, onClick) {
  const b = el("button", "add", text);
  b.type = "button";
  b.addEventListener("click", onClick);
  return b;
}
function labelled(text, control) { const l = el("label", "", text); l.append(control); return l; }

function editorPanel() {
  const e = D.edit;
  const panel = el("div", "panel editor");
  panel.append(el("h3", "", "Your review"));
  const rerender = () => { const fresh = editorPanel(); panel.replaceWith(fresh); };

  // urgency
  const u = el("div", "edit-block");
  u.append(el("h4", "", "How soon should the patient be seen?"));
  const uc = el("div", "urgency-choices");
  Object.entries(URGENCY).forEach(([k, [t, color]]) => {
    const l = el("label");
    const r = el("input"); r.type = "radio"; r.name = "urgency"; r.value = k; r.checked = e.urgency === k;
    r.addEventListener("change", () => (e.urgency = k));
    const dot = el("span", "dot"); dot.style.background = color;
    l.append(r, dot, document.createTextNode(t));
    uc.append(l);
  });
  u.append(uc);
  panel.append(u);

  // summary
  const sm = el("div", "edit-block");
  sm.append(el("h4", "", "Summary for the patient"));
  sm.append(input(e.summary, v => (e.summary = v), { multiline: true, rows: 3, label: "Summary" }));
  panel.append(sm);

  // conditions
  const cb = el("div", "edit-block");
  cb.append(el("h4", "", "Possible explanations"));
  e.possible_conditions.forEach((c, i) => {
    const row = el("div", "edit-row cond");
    row.append(input(c.name, v => (c.name = v), { placeholder: "Condition", label: "Condition" }),
      select(c.likelihood || "medium", [["high", "More likely"], ["medium", "Possible"], ["low", "Less likely"]], v => (c.likelihood = v), "Likelihood"),
      removeBtn(() => { e.possible_conditions.splice(i, 1); rerender(); }, "condition"),
      input(c.reasoning, v => (c.reasoning = v), { multiline: true, placeholder: "Why, in plain words", label: "Reasoning" }));
    cb.append(row);
  });
  cb.append(addBtn("Add explanation", () => { e.possible_conditions.push({ name: "", likelihood: "medium", reasoning: "", sources: [] }); rerender(); }));
  panel.append(cb);

  // advice
  const gb = el("div", "edit-block");
  gb.append(el("h4", "", "What the patient can do now"));
  e.guidance.forEach((g, i) => {
    const row = el("div", "edit-row line");
    row.append(input(g, v => (e.guidance[i] = v), { label: "Advice" }), removeBtn(() => { e.guidance.splice(i, 1); rerender(); }, "advice"));
    gb.append(row);
  });
  gb.append(addBtn("Add advice", () => { e.guidance.push(""); rerender(); }));
  panel.append(gb);

  // medicines
  const mb = el("div", "edit-block");
  mb.append(el("h4", "", "Medicines"));
  mb.append(el("p", "small", "Leave the dose empty to tell the patient to follow the label or a pharmacist."));
  e.medication_suggestions.forEach((m, i) => {
    const row = el("div", "edit-row med");
    row.append(input(m.name, v => (m.name = v), { placeholder: "Medicine", label: "Medicine" }),
      select(String(m.type || "OTC").toUpperCase() === "OTC" ? "OTC" : "Prescription", [["OTC", "Over the counter"], ["Prescription", "Prescription"]], v => (m.type = v), "Type"),
      removeBtn(() => { e.medication_suggestions.splice(i, 1); rerender(); }, "medicine"));
    const why = input(m.rationale, v => (m.rationale = v), { placeholder: "What it's for", label: "What it's for" }); why.classList.add("wide");
    row.append(why);
    const grid = el("div", "dose-grid");
    grid.append(labelled("Dose", input(m.dose.amount, v => (m.dose.amount = v), { placeholder: "500 mg" })),
      labelled("How often", input(m.dose.frequency, v => (m.dose.frequency = v), { placeholder: "every 6 hours if needed" })),
      labelled("Maximum per day", input(m.dose.max_daily, v => (m.dose.max_daily = v), { placeholder: "4 g in 24 hours" })),
      labelled("For how long", input(m.dose.duration, v => (m.dose.duration = v), { placeholder: "3 days" })));
    row.append(grid);
    const caution = input(m.cautions, v => (m.cautions = v), { placeholder: "Caution (optional)", label: "Caution" }); caution.classList.add("wide");
    row.append(caution);
    mb.append(row);
  });
  mb.append(addBtn("Add medicine", () => { e.medication_suggestions.push({ name: "", type: "OTC", rationale: "", cautions: "", sources: [], dose: { amount: "", frequency: "", max_daily: "", duration: "" } }); rerender(); }));
  panel.append(mb);

  // tests
  const tb = el("div", "edit-block");
  tb.append(el("h4", "", "Tests to consider"));
  e.suggested_tests.forEach((t, i) => {
    const row = el("div", "edit-row test");
    row.append(input(t.test, v => (t.test = v), { placeholder: "Test", label: "Test" }), input(t.purpose, v => (t.purpose = v), { placeholder: "Why", label: "Purpose" }),
      removeBtn(() => { e.suggested_tests.splice(i, 1); rerender(); }, "test"));
    tb.append(row);
  });
  tb.append(addBtn("Add test", () => { e.suggested_tests.push({ test: "", purpose: "" }); rerender(); }));
  panel.append(tb);

  // warning signs
  const wb = el("div", "edit-block");
  wb.append(el("h4", "", "Get medical help promptly if"));
  e.warnings.forEach((w, i) => {
    const row = el("div", "edit-row line");
    row.append(input(w, v => (e.warnings[i] = v), { label: "Warning sign" }), removeBtn(() => { e.warnings.splice(i, 1); rerender(); }, "warning sign"));
    wb.append(row);
  });
  wb.append(addBtn("Add warning sign", () => { e.warnings.push(""); rerender(); }));
  panel.append(wb);

  // note + signature
  const nb = el("div", "edit-block");
  nb.append(el("h4", "", "Note to the patient"));
  e.note = e.note ?? "";
  nb.append(input(e.note, v => (e.note = v), { multiline: true, rows: 2, placeholder: "A personal message, shown at the end of the answer", label: "Note to the patient" }));
  const sign = el("div", "sign-row");
  e.doctor = e.doctor ?? recall("cb_doctor_name");
  sign.append(labelled("Your name, as the patient will see it", input(e.doctor, v => { e.doctor = v; store("cb_doctor_name", v); }, { placeholder: "Dr. A. Mehta" })),
    labelled("Internal note (not shown to the patient)", input(e.internal ?? "", v => (e.internal = v), { placeholder: "Optional" })));
  nb.append(sign);
  panel.append(nb);

  const err = el("p", "form-error");
  err.id = "reviewError";
  const actions = el("div", "actions");
  const send = el("button", "btn-primary", "Preview and send");
  send.type = "button";
  send.addEventListener("click", preview);
  const reject = el("button", "btn-danger", "Ask patient to visit instead");
  reject.type = "button";
  reject.addEventListener("click", () => sendReview("reject"));
  actions.append(send, reject);
  panel.append(err, actions);
  return panel;
}

function reviewBody(action) {
  return { doctor_name: (D.edit.doctor || "").trim(), action, assessment: editedAssessment(),
           patient_note: D.edit.note || "", notes: D.edit.internal || "" };
}

async function preview() {
  const err = $("#reviewError");
  err.textContent = "";
  if (!D.edit.doctor?.trim()) { err.textContent = "Enter your name first; the patient sees who reviewed their answer."; return; }
  try {
    const v = await api(`/api/doctor/cases/${D.selected}/preview`, { method: "POST", body: JSON.stringify(reviewBody("approve")) });
    $("#previewBody").replaceChildren(buildResultCard(v, D.cfg));
    $("#previewDialog").showModal();
  } catch (e) { err.textContent = e.message; }
}

async function sendReview(action) {
  const err = $("#reviewError");
  if (err) err.textContent = "";
  if (!D.edit.doctor?.trim()) { if (err) err.textContent = "Enter your name first; the patient sees who reviewed their answer."; return; }
  if (action === "reject") {
    if (!D.edit.note?.trim()) { err.textContent = "Write a note telling the patient what to do instead (for example, visit a clinic today)."; return; }
    if (!confirm("Send the patient your note asking them to be seen in person, without the assessment?")) return;
  }
  const btn = $("#previewSend");
  btn.disabled = true;
  try {
    const r = await api(`/api/doctor/cases/${D.selected}/review`, { method: "POST", body: JSON.stringify(reviewBody(action)) });
    if ($("#previewDialog").open) $("#previewDialog").close();
    toast(r.decision === "rejected" ? "Sent: patient asked to visit in person" : "Sent to the patient");
    await loadQueue();
    await openCase(D.selected);
  } catch (e) {
    if ($("#previewDialog").open) $("#previewDialog").close();
    if (err) err.textContent = e.message; else toast(e.message);
  }
  btn.disabled = false;
}

/* ---------- evidence ---------- */
function evidencePanel(d) {
  const panel = el("div", "panel");
  panel.append(el("h3", "", "Evidence used"));
  if (d.sources.length) {
    const det = el("details");
    det.append(el("summary", "", `Passages from your PDFs (${d.sources.length})`));
    d.sources.forEach(s => { const x = el("div", "source"); x.append(el("b", "", `[${s.tag}] ${s.source}, page ${s.page}`), el("span", "", s.text)); det.append(x); });
    panel.append(det);
  }
  const c = d.checks;
  const lines = [
    ...list(c.allergy_conflicts).map(x => `Allergy conflict: ${x}`),
    ...list(c.not_in_medicines_list).map(x => `Not in your medicines list: ${x}`),
    ...list(c.found_in_medicines_list).map(x => `Found in your medicines list: ${x}`),
    ...list(c.patient_flags),
  ];
  if (lines.length) {
    const det = el("details");
    det.append(el("summary", "", `Automatic checks (${lines.length})`));
    const ul = el("ul");
    lines.forEach(l => ul.append(el("li", "", l)));
    det.append(ul);
    panel.append(det);
  }
  if (d.timings) panel.append(el("p", "small", `Prepared in ${d.timings.total ?? "?"} s (search ${d.timings.retrieval ?? "?"} s, assessment ${d.timings.assessment ?? "?"} s, AI check ${d.timings.review ?? "-"} s).`));
  return panel;
}

init();