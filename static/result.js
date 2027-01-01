"use strict";
/* Shared by the patient page (app.js) and the doctor console (doctor.js):
   draws the patient's result card from the safety-filtered "view" the server builds. */

function cbEl(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function buildResultCard(v, cfg) {
  const el = cbEl;
  const node = el("article", "result");
  const triage = el("header", "triage");
  const icon = el("span", "triage-icon");
  const headText = el("div");
  const title = el("h2", "triage-title");
  const sub = el("p", "triage-text");
  headText.append(title, sub);
  triage.append(icon, headText);
  const body = el("div", "result-body");
  const stamp = el("p", "stamp");
  node.append(triage, body, stamp);
  const section = t => body.append(el("h3", "", t));

  if (v.decision === "rejected") {
    node.dataset.urgency = "rejected";
    icon.textContent = "🩺";
    title.textContent = "Please see a doctor in person";
    sub.textContent = "An online assessment isn't suitable for your situation.";
    body.append(el("p", "", v.rejected_message));
    body.append(el("p", "", `If you feel worse or develop new severe symptoms, call ${cfg.emergency} or ${cfg.ambulance}.`));
  } else {
    node.dataset.urgency = v.urgency;
    icon.textContent = v.urgency_icon;
    title.textContent = v.urgency_title;
    sub.textContent = v.urgency_text;
    if (v.summary) { section("What we understood"); body.append(el("p", "", v.summary)); }
    if (v.conditions?.length) {
      section("Possible explanations");
      body.append(el("p", "med-kind", "These are possibilities to discuss with a doctor, not a diagnosis."));
      const ul = el("ul");
      for (const c of v.conditions) {
        const li = el("li");
        li.append(el("strong", "", c.name), el("span", "likely", c.likelihood));
        if (c.reasoning) li.append(el("div", "", c.reasoning));
        ul.append(li);
      }
      body.append(ul);
    }
    if (v.guidance?.length) {
      section("What you can do now");
      const ul = el("ul");
      v.guidance.forEach(g => ul.append(el("li", "", g)));
      body.append(ul);
    }
    if (v.medicines) {
      section("Medicines");
      const m = v.medicines;
      if (m.blocked_reason) body.append(el("p", "", `We are not suggesting any medicine because ${m.blocked_reason}. Please ask a doctor.`));
      for (const it of m.items) {
        const box = el("div", "med");
        const head = el("div");
        head.append(el("span", "med-name", it.name), document.createTextNode(" "), el("span", "med-kind", `(${it.kind})`));
        box.append(head);
        if (it.rationale) box.append(el("div", "", it.rationale));
        if (it.dose) {
          const d = el("div", "dose");
          d.append(el("strong", "", [it.dose.amount, it.dose.frequency].filter(Boolean).join(", ")));
          if (it.dose.max_daily) d.append(el("div", "max", `Do not take more than ${it.dose.max_daily}.`));
          if (it.dose.duration) d.append(el("div", "", `Use for ${it.dose.duration} at most; see a doctor if you still need it after that.`));
          d.append(el("div", "", "Check that the strength on your pack matches before taking it."));
          if (it.dose.source_ref) d.append(el("div", "src", `Source: ${it.dose.source_ref}`));
          box.append(d);
        } else {
          box.append(el("div", "med-kind", "Use only as directed on the label or by a pharmacist."));
        }
        if (it.caution) box.append(el("div", "caution", `Caution: ${it.caution}`));
        body.append(box);
      }
      m.notes.forEach(n => body.append(el("p", "med-kind", n)));
    }
    if (v.tests?.length) {
      section("Tests a doctor may consider");
      const ul = el("ul");
      v.tests.forEach(t => ul.append(el("li", "", t.purpose ? `${t.test}: ${t.purpose}` : t.test)));
      body.append(ul);
    }
    if (v.warning_signs?.length) {
      section("Get medical help promptly if");
      const ul = el("ul", "warning-list");
      v.warning_signs.forEach(w => ul.append(el("li", "", w)));
      body.append(ul);
    }
  }
  if (v.reviewer_note) {
    section(v.human_reviewed ? "Note from your doctor" : "Note from the reviewer");
    body.append(el("p", "reviewer-note", v.reviewer_note));
  }
  stamp.textContent = `Reviewed by ${v.reviewer_label}. Decision: ${v.decision_label}.`;
  return node;
}