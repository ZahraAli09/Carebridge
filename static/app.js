"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const state = { caseId: null, cfg: null, busy: false, pollTimer: null, tick: null };

const ASSESS_STAGES = ["retrieving", "assessing", "reviewing", "finalizing"];
let STAGE_LABELS = {
  intake: "Reading your answers",
  retrieving: "Searching medical guidelines",
  assessing: "Preparing your assessment",
  reviewing: "Safety check",
  finalizing: "Finalising",
};

/* ---------- tiny safe markdown: escape first, then **bold**, bullet lists, line breaks ---------- */
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function mdLite(text) {
  const lines = esc(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>").replace(/`(.+?)`/g, "<code>$1</code>")
    .replace(/(^|\s)_(.+?)_(?=[\s.,;:)]|$)/gm, "$1<em>$2</em>").split("\n");
  const merged = [];
  for (const raw of lines) {
    const t = raw.trim();
    if (merged.length && t && !t.startsWith("- ") && /^\s{2,}/.test(raw)) merged[merged.length - 1] += " " + t;
    else merged.push(raw);
  }
  let html = "", inList = false;
  for (const raw of merged) {
    const line = raw.trim();
    if (line.startsWith("- ")) {
      if (!inList) { html += "<ul>"; inList = true; }
      html += `<li>${line.slice(2)}</li>`;
      continue;
    }
    if (inList) { html += "</ul>"; inList = false; }
    if (/^#{1,6}\s/.test(line)) html += `<h3>${line.replace(/^#{1,6}\s+/, "")}</h3>`;
    else if (line === "---") html += "<hr>";
    else if (line) html += `<p>${line}</p>`;
  }
  return html + (inList ? "</ul>" : "");
}
function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}
function show(id) {
  for (const s of document.querySelectorAll(".screen")) s.hidden = s.id !== id;
  $("#footnote").hidden = id === "welcome";
  window.scrollTo({ top: 0 });
}

/* ---------- startup ---------- */
async function init() {
  try {
    state.cfg = await (await fetch("/api/config")).json();
  } catch {
    state.cfg = { emergency: "112", ambulance: "108", disclaimer_full: "", disclaimer_short: "" };
  }
  const c = state.cfg;
  if (c.stage_labels) STAGE_LABELS = { ...STAGE_LABELS, ...c.stage_labels };
  // Emergency numbers: tap-to-call on phones (opens the dialer with the number typed in);
  // plain highlighted text on computers, where a tel: link would just open an unrelated app.
  const canCall = window.matchMedia("(pointer: coarse)").matches;
  const fill = (key, num) => document.querySelectorAll(`[data-num="${key}"]`).forEach(n => {
    n.textContent = num;
    if (canCall) { n.href = `tel:${String(num).replace(/[^\d+]/g, "")}`; n.setAttribute("aria-label", `Call ${num}`); }
    else n.removeAttribute("href");
  });
  fill("emergency", c.emergency);
  fill("ambulance", c.ambulance);
  $("#disclaimerBox").innerHTML = mdLite(c.disclaimer_full.replace(/^\s*\*\*⚠️[^\n]*\n/, ""));
  $("#footnote").textContent = c.disclaimer_short;
  $("#footnote").hidden = true;
  $("#kbWarning").hidden = c.kb_ready !== false;

  $("#consent").addEventListener("change", e => ($("#startBtn").disabled = !e.target.checked));
  $("#startBtn").addEventListener("click", startConsultation);
  $("#newBtn").addEventListener("click", () => {
    if (state.busy) return;
    if (!confirm("Start a new consultation? Your current answers will be closed.")) return;
    resetToForm();
  });
  setupForm();
  setupComposer();
}

async function startConsultation() {
  $("#startBtn").disabled = true;
  try {
    const r = await fetch("/api/session", { method: "POST" });
    if (!r.ok) throw new Error(`Server error ${r.status}`);
    state.caseId = (await r.json()).case_id;
    $("#newBtn").hidden = false;
    show("formScreen");
    $('input[name="age"]').focus();
  } catch (e) {
    $("#startBtn").disabled = false;
    alert("Couldn't reach the server. Check that `python server.py` is running.");
  }
}

function resetToForm() {
  clearInterval(state.pollTimer);
  clearInterval(state.waitTick);
  $("#intakeForm").reset();
  for (const group of document.querySelectorAll(".choices")) {
    const attr = group.classList.contains("multi") ? "aria-pressed" : "aria-checked";
    group.querySelectorAll("button").forEach(b => b.setAttribute(attr, "false"));
  }
  document.querySelectorAll("[data-none]").forEach(cb => toggleNone(cb));
  $("#thread").replaceChildren();
  $("#composer").hidden = true;
  $("#formError").textContent = "";
  $("#formSubmit").disabled = false;
  updatePregnancyField();
  startConsultation();
}

/* ---------- form ---------- */
function setupForm() {
  for (const group of document.querySelectorAll(".choices")) {
    const multi = group.classList.contains("multi");
    for (const b of group.querySelectorAll("button")) {
      if (multi) b.setAttribute("aria-pressed", "false");
      else { b.setAttribute("role", "radio"); b.setAttribute("aria-checked", "false"); }
      b.addEventListener("click", () => {
        if (multi) {
          b.setAttribute("aria-pressed", String(b.getAttribute("aria-pressed") !== "true"));
        } else {
          group.querySelectorAll("button").forEach(x => x.setAttribute("aria-checked", String(x === b)));
        }
        if (group.dataset.name === "sex") updatePregnancyField();
      });
    }
  }
  $('input[name="age"]').addEventListener("input", updatePregnancyField);
  for (const cb of document.querySelectorAll("[data-none]")) cb.addEventListener("change", () => toggleNone(cb));
  $("#intakeForm").addEventListener("submit", submitForm);
  const clearError = () => ($("#formError").textContent = "");
  $("#intakeForm").addEventListener("input", clearError);
  $("#intakeForm").addEventListener("click", e => { if (e.target.closest(".choices")) clearError(); });
}

function toggleNone(cb) {
  const input = $(`input[name="${cb.dataset.none}"]`);
  input.disabled = cb.checked;
  if (cb.checked) input.value = "";
}

function choiceValue(name) {
  const group = $(`.choices[data-name="${name}"]`);
  if (group.classList.contains("multi")) {
    return [...group.querySelectorAll('button[aria-pressed="true"]')].map(b => b.dataset.value);
  }
  return group.querySelector('button[aria-checked="true"]')?.dataset.value || "";
}

function updatePregnancyField() {
  const age = parseInt($('input[name="age"]').value, 10);
  const female = choiceValue("sex") === "female";
  $("#pregnancyField").hidden = !(female && (isNaN(age) || (age >= 12 && age <= 55)));
}

function collectForm() {
  const f = $("#intakeForm");
  return {
    age: f.age.value.trim(),
    sex: choiceValue("sex"),
    pregnancy: $("#pregnancyField").hidden ? null : choiceValue("pregnancy") || null,
    complaint: f.complaint.value.trim(),
    duration: choiceValue("duration"),
    severity: choiceValue("severity") || null,
    conditions: choiceValue("conditions"),
    conditions_other: f.conditions_other.value.trim(),
    medications: f.medications.disabled ? "" : f.medications.value.trim(),
    allergies: f.allergies.disabled ? "" : f.allergies.value.trim(),
  };
}

function validate(d) {
  const age = Number(d.age);
  if (!d.age || !Number.isInteger(age) || age < 0 || age > 120) return ["Enter your age in years.", 'input[name="age"]'];
  if (!d.sex) return ["Choose a gender.", '.choices[data-name="sex"] button'];
  if (!$("#pregnancyField").hidden && !d.pregnancy) return ["Tell us if you're pregnant or breastfeeding (or choose 'Not sure').", '.choices[data-name="pregnancy"] button'];
  if (d.complaint.length < 3) return ["Describe your main symptom.", 'textarea[name="complaint"]'];
  if (!d.duration) return ["Choose how long you've had it.", '.choices[data-name="duration"] button'];
  if (!d.medications && !$('[data-none="medications"]').checked) return ["List your medicines, or tick 'I don't take any medicines'.", 'input[name="medications"]'];
  if (!d.allergies && !$('[data-none="allergies"]').checked) return ["List your allergies, or tick 'I have no known allergies'.", 'input[name="allergies"]'];
  return null;
}

function formSummary(d) {
  const dur = $(`.choices[data-name="duration"] button[data-value="${CSS.escape(d.duration)}"]`)?.textContent || d.duration;
  const conds = [...d.conditions, ...(d.conditions_other ? [d.conditions_other] : [])];
  const lines = [
    `${d.age} years, ${d.sex}${d.pregnancy && d.pregnancy !== "not pregnant" ? `, ${d.pregnancy}` : ""}`,
    `${d.complaint}`,
    `${d.duration === "today" ? "Since today" : `For ${dur.toLowerCase()}`}${d.severity ? `, ${d.severity}` : ""}`,
    `Conditions: ${conds.length ? conds.join(", ") : "none"}`,
    `Medicines: ${d.medications || "none"}`,
    `Allergies: ${d.allergies || "none"}`,
  ];
  return lines.join("\n");
}

async function submitForm(e) {
  e.preventDefault();
  if (state.busy) return;
  const d = collectForm();
  const problem = validate(d);
  if (problem) {
    $("#formError").textContent = problem[0];
    $(problem[1])?.focus();
    return;
  }
  $("#formError").textContent = "";
  $("#formSubmit").disabled = true;
  show("chatScreen");
  addBubble("user", formSummary(d), "form-summary");
  const ok = await streamRequest(`/api/session/${state.caseId}/form`, d);
  if (!ok) {
    $("#formSubmit").disabled = false;
  }
}

/* ---------- chat ---------- */
function setupComposer() {
  const input = $("#msgInput");
  input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 160) + "px"; });
  input.addEventListener("keydown", e => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#composer").requestSubmit(); }
  });
  $("#composer").addEventListener("submit", async e => {
    e.preventDefault();
    const text = input.value.trim();
    if (!text || state.busy) return;
    input.value = "";
    input.style.height = "auto";
    addBubble("user", text);
    await streamRequest(`/api/session/${state.caseId}/message`, { text });
  });
}

function addBubble(role, text, extra = "") {
  const b = el("div", `bubble ${role} ${extra}`.trim());
  if (role === "assistant") b.innerHTML = mdLite(text);
  else b.textContent = text;
  $("#thread").append(b);
  b.scrollIntoView({ behavior: "smooth", block: "end" });
  return b;
}

/* ---------- progress ---------- */
function startProgress() {
  const p = $("#progress");
  $("#stageList").replaceChildren();
  p.hidden = false;
  const t0 = performance.now();
  $("#elapsed").textContent = "0 s";
  clearInterval(state.tick);
  state.tick = setInterval(() => ($("#elapsed").textContent = `${Math.round((performance.now() - t0) / 1000)} s`), 500);
}
function setStage(stage) {
  const list = $("#stageList");
  const wanted = ASSESS_STAGES.includes(stage) ? ASSESS_STAGES : ["intake"];
  if (list.dataset.mode !== wanted.join()) {
    list.dataset.mode = wanted.join();
    list.replaceChildren(...wanted.map(s => { const li = el("li", "", STAGE_LABELS[s]); li.dataset.stage = s; return li; }));
  }
  let passed = true;
  for (const li of list.querySelectorAll("li")) {
    const current = li.dataset.stage === stage;
    if (current) passed = false;
    li.className = current ? "active" : passed ? "done" : "";
  }
  $("#progress").scrollIntoView({ behavior: "smooth", block: "end" });
}
function stopProgress() {
  clearInterval(state.tick);
  $("#progress").hidden = true;
  delete $("#stageList").dataset.mode;
}

/* ---------- streaming request ---------- */
async function streamRequest(url, body) {
  state.busy = true;
  $("#composer").hidden = true;
  startProgress();
  setStage("intake");
  let finalState = null, ok = true;
  try {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.error || err.detail || `Server error ${r.status}`);
    }
    const reader = r.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let nl;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        const ev = JSON.parse(line);
        if (ev.type === "stage") setStage(ev.stage);
        else if (ev.type === "error") addBubble("assistant", `Something went wrong: ${ev.message}`, "error");
        else if (ev.type === "done") { finalState = ev.state; stopProgress(); renderItems(ev.items || []); }
      }
    }
  } catch (e) {
    ok = false;
    stopProgress();
    addBubble("assistant", `${e.message}. Please try again. If you feel unwell, call ${state.cfg.emergency}.`, "error");
  }
  stopProgress();
  state.busy = false;
  if (finalState === "intake" || (!ok && finalState === null)) {
    $("#composer").hidden = false;
    $("#msgInput").focus();
  }
  if (finalState === "pending_review") pollForDoctor();
  return ok;
}

function renderItems(items) {
  for (const it of items) {
    try {
      if (it.kind === "result" && it.view) renderResult(it.view);
      else if (it.kind === "emergency") renderEmergency(it);
      else if (it.kind === "pending") renderPending(it.text);
      else addBubble("assistant", it.text);
    } catch (err) {
      // Never leave the patient without their answer: fall back to the plain-text version.
      console.error("CareBridge: couldn't draw this part of the page, showing plain text instead.", err);
      if (it.text) addBubble("assistant", it.text.replace(/<\/?small>/g, ""));
    }
  }
}

/* ---------- result card (drawn by result.js) ---------- */
function renderResult(v) {
  const node = buildResultCard(v, state.cfg);
  $("#thread").append(node);
  node.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderEmergency(it) {
  const card = el("div", it.mental_health ? "alert-card calm" : "alert-card");
  let text = it.text, reason = "";
  if (!it.mental_health && text.startsWith("🚨")) {         // first line repeats the heading; keep only its reason
    const [first, ...rest] = text.split("\n");
    reason = (first.match(/\(([^)]+)\)/) || [])[1] || "";
    text = rest.join("\n");
  }
  card.innerHTML = mdLite(text);
  if (reason) card.prepend(el("p", "", `Warning sign: ${reason}.`));
  const row = el("div", "call-row");
  const call = (num, label) => {
    const a = el("a", "call-btn", label);
    a.href = `tel:${String(num).replace(/[^\d+]/g, "")}`;
    return a;
  };
  if (it.mental_health) {
    const digits = (state.cfg.mental_health.match(/\d[\d\s]{2,}\d/) || [""])[0];
    if (digits) row.append(call(digits, `Call ${digits.trim()}`));
    row.append(call(state.cfg.emergency, `Emergency ${state.cfg.emergency}`));
  } else {
    row.append(call(state.cfg.emergency, `Call ${state.cfg.emergency}`), call(state.cfg.ambulance, `Ambulance ${state.cfg.ambulance}`));
  }
  card.prepend(row);
  card.prepend(el("h2", "", it.mental_health ? "You don't have to face this alone" : "This may be an emergency"));
  $("#thread").append(card);
  card.scrollIntoView({ behavior: "smooth", block: "start" });
}

function renderPending(text) {
  const box = el("div", "pending");
  box.id = "pendingBox";
  const head = el("div", "pending-head");
  head.append(el("span", "pending-dot"), el("strong", "", "Waiting for the doctor's review"));
  box.append(head, el("p", "", text));
  const since = el("p", "med-kind", "");
  box.append(since);
  $("#thread").append(box);
  box.scrollIntoView({ behavior: "smooth", block: "end" });
  const t0 = Date.now();
  state.waitTick = setInterval(() => {
    const m = Math.floor((Date.now() - t0) / 60000);
    since.textContent = m < 1 ? "Sent just now." : `Waiting ${m} minute${m === 1 ? "" : "s"}.`;
  }, 1000);
}

function pollForDoctor() {
  clearInterval(state.pollTimer);
  const every = Math.max(2, Number(state.cfg.poll_seconds) || 5) * 1000;
  state.pollTimer = setInterval(async () => {
    try {
      const r = await fetch(`/api/session/${state.caseId}/status`);
      if (!r.ok) return;
      const s = await r.json();
      if (s.state === "completed") {
        clearInterval(state.pollTimer);
        clearInterval(state.waitTick);
        const box = $("#pendingBox");
        if (box) {
          box.classList.add("done");
          box.querySelector(".pending-head strong").textContent = "Your doctor has reviewed your assessment";
          box.querySelectorAll("p").forEach(p => p.remove());
        }
        if (!(s.items || []).length) console.error("CareBridge: the doctor's answer arrived empty", s);
        renderItems(s.items || []);
      }
    } catch (err) { console.warn("CareBridge: checking for the doctor's answer failed, retrying", err); }
  }, every);
}

init();