  const SDK = "https://esm.sh/retell-client-js-sdk@3.0.5";
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; };
  const button = $("call"), status = $("status");
  let client = null, live = false, myCall = null, myFault = "", filter = "people", firstPaint = true;
  let tenant = "brasswick", companyList = [], faultList = [];
  const seenStamps = new Set(), seenCalls = new Set(), openCalls = new Set();

  const VERDICT = { kept: "Kept", broken: "Broken", mismatch: "Wrong", unreported_action: "Not told", repaired: "Repaired", unverifiable: "Can’t check" };
  const STEP = { detected: "found by the check", rebooked: "booked again", moved_back: "moved back", read_back: "confirmed in the database",
                 urgent_task_created: "urgent task for a person", task_created: "task for a person", cancelled_now: "cancelled" };
  const TOOL = { check_service_area: "Checked the service area", get_open_slots: "Looked up open times", book_visit: "Booked the visit",
                 find_booking: "Looked up a booking", reschedule_visit: "Moved the visit", cancel_visit: "Cancelled the visit",
                 page_on_call: "Paged the on-call technician", take_message: "Took a message for the office",
                 request_callback: "Set a call-back" };
  const NEEDS_REPAIR = ["broken", "mismatch", "unreported_action"];
  const CHANNEL = { phone: "Phone", web: "Browser" };
  const RECENT_MS = 30 * 60 * 1000;
  const PINNED = new URLSearchParams(location.search).get("call");
  // The voice platform's own cost lines. Names not listed here are shown as they come.
  const PRODUCT = { retell_voice_engine: "Voice platform", platform_tts: "Voice", gpt_4_1_mini: "Language model", gpt_4_1: "Language model" };
  const words = (s) => s.replaceAll("_", " ");
  const product = (p) => PRODUCT[p] || (/tts|eleven|cartesia|minimax|fish|inworld/.test(p) ? "Voice"
    : /telephony|twilio|telnyx|sip|phone/.test(p) ? "Phone line"
    : /gpt|claude|gemini|llm|tell/.test(p) ? "Language model" : words(p));
  const cents = (n) => (n >= 10 ? n.toFixed(1) : n.toFixed(2)).replace(/\.?0+$/, "") + "¢";
  // Per minute: the sum of the platform's own unit prices when it gave them. Otherwise cost
  // divided by length, and only for a call long enough for that to mean something.
  const perMinute = (c) => (c.cost_parts || []).length ? c.cost_parts.reduce((n, p) => n + p.cents_per_minute, 0)
    : c.cost_cents != null && c.duration_ms > 30000 ? c.cost_cents / (c.duration_ms / 60000) : null;
  const dialable = (n) => { const m = /^\+1(\d{3})(\d{3})(\d{4})$/.exec(n || ""); return m ? `+1 (${m[1]}) ${m[2]}-${m[3]}` : n; };
  const spoken = (n) => ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"][n] || String(n);
  const ms = (n) => n == null ? "–" : n >= 1000 ? (n / 1000).toFixed(1) + " s" : Math.round(n) + " ms";
  const when = (iso) => iso ? new Date(iso).toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
  const ago = (s) => s == null ? "never" : s < 90 ? Math.round(s) + " s ago" : s < 5400 ? Math.round(s / 60) + " min ago"
    : s < 129600 ? Math.round(s / 3600) + " h ago" : Math.round(s / 86400) + " days ago";
  const initials = (name) => name.split(/\s+/).filter(w => /^[A-Za-z]/.test(w)).slice(0, 2).map(w => w[0].toUpperCase()).join("");
  const icon = (id) => { const s = document.createElementNS("http://www.w3.org/2000/svg", "svg"); s.setAttribute("class", "ico");
    const u = document.createElementNS("http://www.w3.org/2000/svg", "use"); u.setAttribute("href", "#" + id); s.append(u); return s; };
  const stat = (id, text, ok = true) => { const n = $(id); n.replaceChildren(); if (text) n.append(el("i", "pip " + (ok ? "ok" : "warn")), el("span", "", text)); };
  const length = (n) => n == null ? null : Math.floor(n / 60000) + "m " + String(Math.round(n % 60000 / 1000)).padStart(2, "0") + "s";

  // ---- which screen
  const VIEWS = ["call", "live", "schedule", "calls", "system", "safeguards"];
  function route() {
    let v = location.hash.slice(1);
    if (v === "latest") v = "live";
    if (v === "edges") v = "safeguards";
    if (v === "how") v = "system";
    if (!VIEWS.includes(v)) v = PINNED ? "live" : "call";
    for (const name of VIEWS) $("view-" + name).hidden = name !== v;
    document.querySelectorAll("#nav a").forEach(a => a.dataset.view === v ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));
    window.scrollTo(0, 0);
  }
  window.addEventListener("hashchange", route);
  route();

  // ---- which company
  function pick(id) {
    const c = companyList.find(x => x.id === id) || companyList[0];
    if (!c) return;
    tenant = c.id;
    document.querySelectorAll("#companies button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.id === c.id)));
    $("co-name").textContent = c.name; $("co-mark").textContent = initials(c.name); $("co").open = false;
    week = null; schedKey = ""; seenVisits = null; sched();
    const dial = $("dial-link"); $("dial").hidden = false; dial.classList.toggle("none", !c.phone);
    $("dial").firstElementChild.textContent = c.phone ? "Call from any phone" : "No phone number for this company yet";
    if (c.phone) { dial.textContent = dialable(c.phone); dial.href = "tel:" + c.phone; }
    else { dial.textContent = "Browser calls only"; dial.removeAttribute("href"); }
    const mins = Math.round((c.max_call_seconds || 240) / 60);
    $("note-limits").textContent = `Both companies are made up. Calls are transcribed, so use made-up details. A call ends after ${spoken(mins)} minutes.`;
    $("fault-box").hidden = !c.faults;
    if (!c.faults) { $("fault").value = ""; describeFault(); }
    $("issue").replaceChildren(...(c.services || []).map(s => { const o = el("option", "", s); o.value = s; return o; }));
    if (!c.calls_on) status.textContent = "Calls to " + c.name + " are not switched on yet.";
    else if (!live) status.textContent = c.resting || "";
  }
  fetch("/api/v1/companies").then(r => r.json()).then(list => {
    companyList = list;
    const bar = $("companies");
    for (const c of list) {
      const b = el("button"); b.type = "button"; b.dataset.id = c.id;
      b.append(el("span", "mark", initials(c.name)), el("span", "", c.name), icon("i-check"));
      b.addEventListener("click", () => { if (!live) pick(c.id); else $("co").open = false; });
      bar.append(b);
    }
    bar.hidden = list.length < 2;
    pick(tenant);
  }).catch(() => {});
  document.addEventListener("click", (e) => { if (!$("co").contains(e.target)) $("co").open = false; });

  // ---- what to break on purpose
  function describeFault() {
    const f = faultList.find(x => x.id === $("fault").value);
    $("fault-what").textContent = f ? f.what + " " + f.expect : "The call goes through untouched.";
  }
  fetch("/api/v1/faults").then(r => r.json()).then(list => {
    faultList = list;
    for (const f of list) { const o = el("option", "", f.title); o.value = f.id; $("fault").append(o); }
  }).catch(() => {});
  $("fault").addEventListener("change", describeFault);

  // ---- the numbers above the list of calls
  async function score() {
    try {
      const s = await (await fetch("/api/v1/scoreboard")).json();
      const organic = s.calls.find(c => c.origin === "organic");
      $("t-answer").textContent = ms(organic?.e2e_p50_ms);
      const count = (p) => Object.values(p || {}).reduce((n, x) => n + x, 0);
      $("t-checked").textContent = Object.values(s.promises).reduce((n, p) => n + count(p), 0);
      $("t-repaired").textContent = s.incidents.repaired;
      $("t-repaired-label").textContent = "put right without a person" + (s.incidents.avg_seconds_to_repair == null ? "" : ", in about " + Math.round(s.incidents.avg_seconds_to_repair) + " s");
      $("t-refused").textContent = s.unsigned_requests_refused;
      $("f-reply").textContent = ms(organic?.e2e_p50_ms);
      system(s, Object.values(s.promises).reduce((n, p) => n + count(p), 0));
    } catch { health("Not reachable", false); }
  }

  function health(text, ok) { $("beat").replaceChildren(el("i", "pip " + (ok ? "ok" : "warn")), el("span", "", text)); }
  // Each part of the system, with the newest thing known about it.
  function system(s, checked) {
    const a = s.activity || {}, m = s.mirror, beat = s.checker_last_seen_seconds_ago;
    const checkerOk = beat != null && beat < 90, flowsOk = m.last_drift_check_seconds_ago != null && m.last_drift_check_seconds_ago < 420;
    const copyOk = !m.dead && m.waiting < 10;
    health(!checkerOk ? "Checker is silent" : !flowsOk ? "Workflows are silent" : !a.voice_on ? "Voice is not connected"
      : !copyOk ? "Calendar copy is behind" : "All parts running", checkerOk && flowsOk && a.voice_on && copyOk);
    stat("s-voice", a.voice_on ? "Last call " + ago(a.last_call_seconds_ago) : "Not connected", !!a.voice_on);
    stat("s-flows", `${s.tools.calls} requests, 95% within ${Math.round(s.tools.p95_ms ?? 0)} ms. ${s.unsigned_requests_refused} forged ones refused.`, flowsOk);
    stat("s-db", a.visits_ahead == null ? "" : a.visits_ahead + (a.visits_ahead === 1 ? " visit ahead" : " visits ahead"));
    const google = m.target === "google";
    $("cal-name").textContent = google ? "Google Calendar and Sheet" : "Calendar and sheet";
    $("cal-where").textContent = google ? "Google’s cloud" : "This server, a built-in stand-in for Google Calendar";
    stat("s-cal", `${m.mirrored} copied, ${m.waiting} waiting. Compared ${ago(m.last_drift_check_seconds_ago)}.`, copyOk && flowsOk);
    stat("s-check", checkerOk ? `Running. ${checked} promises checked.` : "Silent since " + ago(beat), checkerOk);
    const i = s.incidents;
    stat("s-repair", `${i.repaired} repaired` + (i.avg_seconds_to_repair == null ? "" : `, about ${Math.round(i.avg_seconds_to_repair)} s after the call`));
    stat("s-person", `${i.handed_to_person} handed over, ${i.open} open`, !i.open);
  }
  // The newest real call, as a path through the parts.
  function trace(calls) {
    const c = calls.find(x => x.origin !== "simulated" && x.ended_at && x.checked && (x.tools.length || x.verdicts.length));
    const line = $("sys-trace");
    document.querySelectorAll(".node.used").forEach(n => n.classList.remove("used"));
    line.hidden = !c;
    if (!c) return;
    const booked = c.tools.filter(t => t.ok && ["book_visit", "reschedule_visit", "cancel_visit"].includes(t.tool)).length;
    const bad = c.verdicts.filter(v => NEEDS_REPAIR.includes(v.verdict)).length, fixed = c.incidents.filter(i => i.status === "repaired").length;
    const used = ["n-caller", "n-voice"];
    if (c.tools.length) used.push("n-flows", "n-db");
    if (booked) used.push("n-cal");
    if (c.checked) used.push("n-check");
    if (c.incidents.length) used.push("n-repair");
    if (c.incidents.some(i => i.status !== "repaired")) used.push("n-person");
    used.forEach(id => $(id).classList.add("used"));
    const n = c.verdicts.filter(v => v.verdict !== "repaired").length;
    const parts = [`${c.tools.length} ${c.tools.length === 1 ? "request" : "requests"} through the workflows`
      + (c.tools.length ? `, the slowest ${Math.max(...c.tools.map(t => t.ms))} ms` : ""),
      `${n} ${n === 1 ? "promise" : "promises"} checked`];
    if (bad) parts.push(`${bad} found untrue`);
    if (fixed) parts.push(`${fixed} repaired`);
    line.replaceChildren(el("b", "", "The latest call, " + ago((Date.now() - new Date(c.ended_at)) / 1000) + ": "), parts.join(", ") + ". The parts it touched are outlined.");
  }

  // ---- the week's visits
  let week = null, schedKey = "", seenVisits = null;
  const date = (iso) => new Date(iso + "T12:00:00");
  const clock = (hm) => { let [h, m] = hm.split(":").map(Number); const ap = h >= 12 ? "pm" : "am"; h = h % 12 || 12; return (m ? h + ":" + String(m).padStart(2, "0") : h) + " " + ap; };
  const span = (s) => { const a = clock(s.start), b = clock(s.end); return (a.slice(-2) === b.slice(-2) ? a.slice(0, -3) : a) + " to " + b; };
  const job = (j) => { const w = words(j); return w[0].toUpperCase() + w.slice(1); };
  async function sched() {
    try {
      const q = new URLSearchParams({ tenant }); if (week) q.set("start", week);
      const s = await (await fetch("/api/v1/schedule?" + q)).json();
      if (s.tenant !== tenant || !s.days) return;
      if (s.this_week) facts(s);
      const key = JSON.stringify(s, (k, v) => k === "booked_seconds_ago" ? undefined : v);
      if (key !== schedKey) { schedKey = key; drawSchedule(s); }
    } catch { /* keep what is on screen */ }
  }
  function facts(s) {
    let next = null;
    for (const d of s.days) { const slot = d.slots.find(x => !x.past && x.visits.length < s.crews.length); if (slot) { next = [d, slot]; break; } }
    const today = s.days.findIndex(d => d.today);
    $("f-next").textContent = !next ? "Next week" : (next[0].today ? "Today" : s.days.indexOf(next[0]) === today + 1 ? "Tomorrow"
      : date(next[0].date).toLocaleDateString("en-US", { weekday: "long" })) + ", " + span(next[1]);
    $("f-week").textContent = s.visits + (s.visits === 1 ? " visit" : " visits");
  }
  function drawSchedule(s) {
    const a = date(s.days[0].date), b = date(s.days[6].date), month = (d) => d.toLocaleDateString("en-US", { month: "long" });
    $("sched-range").textContent = a.getMonth() === b.getMonth() ? `${a.getDate()} to ${b.getDate()} ${month(b)} ${b.getFullYear()}`
      : `${a.getDate()} ${month(a)} to ${b.getDate()} ${month(b)} ${b.getFullYear()}`;
    $("sched-count").textContent = s.visits ? s.visits + (s.visits === 1 ? " visit booked" : " visits booked") : "Nothing booked";
    const win = s.window_minutes === 120 ? "two-hour" : s.window_minutes === 60 ? "one-hour" : s.window_minutes + "-minute";
    $("sched-sub").textContent = `Every visit the front desk has booked for ${s.name}. Each ${win} window takes up to ${spoken(s.crews.length)}.`;
    const cal = $("sched-cal"); cal.replaceChildren();
    if (s.calendar.target !== "google") cal.textContent = "Copied to a built-in calendar stand-in";
    else if (s.calendar.url) { const l = el("a", "", "Open in Google Calendar"); l.href = s.calendar.url; l.target = "_blank"; l.rel = "noopener"; cal.append(l); }
    else cal.textContent = "Copied to Google Calendar";
    $("wk-now").disabled = s.this_week;

    const first = seenVisits === null; if (first) seenVisits = new Set();
    const crew = Object.fromEntries(s.crews.map(c => [c.id, c.name]));
    const rows = [...new Set(s.days.flatMap(d => d.slots.map(x => x.start)))].sort();
    const cells = [el("div", "c1 r1")];
    const place = (n, col, row, rowSpan = 1) => { n.style.gridColumn = col; n.style.gridRow = row + (rowSpan > 1 ? " / span " + rowSpan : ""); if (col === 1) n.classList.add("c1"); if (row === 1) n.classList.add("r1"); cells.push(n); return n; };
    s.days.forEach((d, i) => {
      const h = el("div", "dayh" + (d.today ? " today" : "")); h.setAttribute("role", "columnheader");
      h.append(date(d.date).toLocaleDateString("en-US", { weekday: "short" }), el("b", "", String(date(d.date).getDate())));
      place(h, i + 2, 1);
    });
    rows.forEach((start, r) => {
      const any = s.days.flatMap(d => d.slots).find(x => x.start === start);
      place(el("div", "timeh", span(any)), 1, r + 2);
    });
    s.days.forEach((d, i) => {
      if (!d.slots.length) { place(el("div", "shut", d.closed_for ? "Closed for " + d.closed_for : "Closed"), i + 2, 2, Math.max(rows.length, 1)); return; }
      rows.forEach((start, r) => {
        const slot = d.slots.find(x => x.start === start);
        if (!slot) { place(el("div", "shut", ""), i + 2, r + 2); return; }
        const cell = el("div", "cell" + (slot.past ? " past" : "") + (d.today ? " today" : ""));
        for (const v of slot.visits) {
          const isNew = !first && !seenVisits.has(v.ref); seenVisits.add(v.ref);
          const chip = el("div", "visit" + (v.status === "completed" ? " done" : "") + (v.origin === "simulated" ? " test" : "") + (isNew ? " new" : ""));
          chip.append(el("b", "", job(v.job_type)), el("small", "", (crew[v.crew] || v.crew) + ", " + v.ref + (v.origin === "simulated" ? ", test" : "")));
          chip.title = v.calendar === "done" ? "Copied to the calendar" : v.calendar === "pending" ? "Waiting to be copied to the calendar" : "";
          cell.append(chip);
        }
        const free = s.crews.length - slot.visits.length;
        if (!slot.past && free > 0) cell.append(el("span", "free", free === s.crews.length ? "Free" : free + " more free"));
        place(cell, i + 2, r + 2);
      });
    });
    $("sched").replaceChildren(...cells);
  }
  const shift = (days) => { const base = schedKey ? JSON.parse(schedKey).week_start : null; if (!base) return;
    const d = date(base); d.setDate(d.getDate() + days); week = d.toISOString().slice(0, 10); sched(); };
  $("wk-prev").addEventListener("click", () => shift(-7));
  $("wk-next").addEventListener("click", () => shift(7));
  $("wk-now").addEventListener("click", () => { week = null; sched(); });

  // ---- one call
  function found(v) {
    const ev = v.evidence[0];
    if (!ev) return ["Nothing to look at", true];
    if (!ev.found || !ev.observed) return [ev.system === "tasks" ? "No task" : ev.system === "price_list" ? "Not on the price list" : "No booking", true];
    const o = ev.observed;
    if (ev.system === "tasks") return ["A task for the office", false];
    if (ev.system === "price_list") return ["On the price list", false];
    return [`${o.ref}, ${o.status}, ${o.window}`, NEEDS_REPAIR.includes(v.verdict) && v.verdict !== "unreported_action"];
  }
  function said(v) {
    if (v.said) return "“" + v.said + "”";
    if (v.source === "database") return "“I couldn’t confirm that just now.”";
    if (v.kind === "booked") return "The agent said it was booked. Nothing confirmed it.";
    if (v.kind === "callback") return v.asked ? "The caller asked to be called back." : "The agent promised a call back.";
    if (v.kind === "price") return "The agent quoted a price.";
    return "The agent said it was " + v.kind + ".";
  }
  // One word for how a call ended up, for the list.
  function result(c) {
    if (!c.ended_at && !c.checked) return ["In progress", ""];
    if (c.ended_at && !c.duration_ms) return ["Did not connect", ""];
    if (!c.checked) return ["Checking", ""];
    if (c.incidents.some(i => i.status !== "repaired")) return ["Needs a person", "person"];
    if (c.verdicts.some(v => v.verdict === "repaired")) return ["Repaired", "repaired"];
    const bad = c.verdicts.find(v => NEEDS_REPAIR.includes(v.verdict));
    if (bad) return [VERDICT[bad.verdict], bad.verdict];
    if (!c.verdicts.length) return ["Nothing promised", ""];
    return ["Kept", "kept"];
  }
  const how = (c) => c.origin === "simulated" ? "Automated test" + (c.fault ? ", " + words(c.fault) : "")
    : (CHANNEL[c.channel] || "Call") + (c.fault ? ", breaking: " + words(c.fault) : "");
  function entry(c) {
    const box = el("details", "entry" + (!firstPaint && !seenCalls.has(c.call_id) ? " new" : ""));
    seenCalls.add(c.call_id);
    box.open = openCalls.has(c.call_id);
    box.addEventListener("toggle", () => box.open ? openCalls.add(c.call_id) : openCalls.delete(c.call_id));
    const head = el("summary");
    const [label, cls] = result(c);
    head.append(el("span", "", when(c.started_at || c.created_at)), el("span", "", c.company || ""), el("span", "dim", how(c)),
      el("span", "dim", length(c.duration_ms) || ""), el("span", "dim", c.cost_cents != null ? cents(c.cost_cents) : ""), el("span", "stamp " + cls, label));
    const detail = el("div", "detail");
    if (c.tools.length) {
      const ol = el("ol", "steps");
      for (const t of c.tools) { const li = el("li"); li.append(el("span", "dot" + (t.ok ? "" : " bad")), el("span", "", (TOOL[t.tool] || words(t.tool)) + (t.ok ? "" : ", it failed")), el("span", "ms", t.ms + " ms")); ol.append(li); }
      detail.append(ol);
    }
    if (!c.checked) detail.append(el("p", "note", c.ended_at ? "Waiting for the check." : "The call is in progress."));
    else if (!c.verdicts.length) detail.append(el("p", "note", "Nothing was promised on this call, so there was nothing to check."));
    detail.append(...promises(c, "feed"));
    const facts = [c.e2e_p50 ? "Replied in about " + ms(c.e2e_p50) + "." : "", perMinute(c) ? "Cost " + cents(perMinute(c)) + " a minute." : ""].filter(Boolean).join(" ");
    if (facts) detail.append(el("p", "note", facts));
    box.append(head, detail);
    return box;
  }
  // What was said next to what was found, one block per promise, then any repair.
  function promises(c, where) {
    const out = [];
    for (const v of c.verdicts.filter(v => v.verdict !== "repaired")) {
      const fixed = c.verdicts.find(r => r.verdict === "repaired" && r.kind === v.kind && r.ref === v.ref);
      const shown = fixed ? "repaired" : v.verdict;
      const row = el("div", "promise");
      const a = el("div"); a.append(el("small", "", "The agent said"), el("p", "", said(v)));
      const [text, bad] = found(v);
      const b = el("div"); b.append(el("small", "", "The check found"), el("p", bad ? "none" : "", text));
      const key = where + c.call_id + v.kind + (v.ref || "") + shown;
      const stamp = el("span", "stamp " + shown + (!firstPaint && !seenStamps.has(key) ? " fresh" : ""), VERDICT[shown]);
      seenStamps.add(key);
      row.append(a, b, stamp, el("p", "why", fixed ? v.reason + " " + fixed.reason : v.reason));
      out.push(row);
    }
    for (const i of c.incidents) {
      const r = el("div", "repair" + (i.status === "open" ? " open" : ""));
      const took = i.closed_at ? Math.max(0, (new Date(i.closed_at) - new Date(c.ended_at || i.opened_at)) / 1000) : null;
      r.append(el("b", "", i.status === "repaired" ? "Repaired:" : i.status === "open" ? "Needs a person:" : "Handed to a person:"), i.steps.map(s => STEP[s.step] || s.step).join(", then "));
      if (took != null && i.status === "repaired") r.append(`. Done ${took.toFixed(0)} s after the call ended.`);
      out.push(r);
    }
    return out;
  }

  // ---- every call
  async function feed() {
    try {
      const all = (await (await fetch("/api/v1/calls?limit=100")).json()).calls;
      const shown = all.filter(c => filter === "all" || (filter === "tests") === (c.origin === "simulated")).slice(0, 40);
      const list = $("feed");
      if (!shown.length) list.replaceChildren(el("p", "empty", filter === "tests" ? "No automated tests have run yet." : "No calls yet. Dial the number or call from this browser."));
      else list.replaceChildren(...shown.map(entry));
      const recent = all.filter(c => c.origin !== "simulated").slice(0, 3);
      $("recent-box").hidden = !recent.length; $("recent").replaceChildren(...recent.map(entry));
      latest(all); trace(all);
      firstPaint = false;
    } catch { /* keep what is on screen */ }
  }
  for (const b of document.querySelectorAll(".filters button")) b.addEventListener("click", () => {
    filter = b.dataset.filter;
    document.querySelectorAll(".filters button").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
    firstPaint = true; feed();
  });

  // ---- the live call, step by step: the visitor's own, or the newest one anybody made
  function latest(calls) {
    let c = myCall ? calls.find(x => x.call_id === myCall) : null;
    const waitingForMine = !c && myCall && live;
    // ?call=<id> keeps this screen on one earlier call, to show it again later.
    if (!c && !waitingForMine && PINNED) c = calls.find(x => x.call_id === PINNED) || null;
    if (!c && !waitingForMine) c = calls.find(x => x.origin !== "simulated" && (!x.ended_at || x.duration_ms > 0)) || null;
    const on = !!c || waitingForMine;
    $("latest-empty").hidden = on; $("latest-body").hidden = !on;
    const meta = $("latest-meta"); meta.replaceChildren();
    const going = on && (c ? !c.ended_at : live);
    $("nav-live").hidden = !going; $("hang").hidden = !live;
    if (!on) { $("latest-h").textContent = "Live call"; return; }
    const mineToo = c ? c.call_id === myCall : true;
    $("latest-h").textContent = mineToo ? "Your call" : c.call_id === PINNED ? "An earlier call" : going ? "Live call" : "Latest call";
    if (c) {
      if (c.company) meta.append(el("span", "", c.company));
      meta.append(el("span", "", how(c)));
    }
    if (going) { const s = el("span"); s.append(el("i", "livedot"), "In progress"); meta.append(s); }
    else if (c.ended_at) {
      const ago = Math.max(0, Math.round((Date.now() - new Date(c.ended_at)) / 1000));
      meta.append(el("span", "", length(c.duration_ms) || ""),
        el("span", "", ago < 90 ? "Ended " + ago + " s ago" : ago < 3600 ? "Ended " + Math.round(ago / 60) + " min ago" : when(c.ended_at)));
    }

    const steps = [];
    const add = (text, cls = "", right = "") => steps.push([text, cls, right]);
    if (!c) { if (myFault) add("Set to break: " + words(myFault)); add("Waiting for the call to connect", "wait"); }
    else {
      add(c.ended_at && !c.duration_ms ? "The call did not connect" : "Call answered" + (c.e2e_p50 ? ". It replies in about " + ms(c.e2e_p50) : ""));
      for (const t of c.tools) add((TOOL[t.tool] || words(t.tool)) + (t.ok ? "" : ", it failed"), t.ok ? "" : "bad", t.ms + " ms");
      if (going) add(c.tools.length ? "Call in progress" : "Talking", "wait");
      else if (!c.checked) add("Call ended. Checking what was promised", "wait");
      else {
        if (!c.verdicts.length) add("Checked: nothing was promised");
        const checked = (v) => add("Checked: " + VERDICT[v.verdict].toLowerCase() + ". " + v.reason, NEEDS_REPAIR.includes(v.verdict) ? "bad" : "");
        c.verdicts.filter(v => v.verdict !== "repaired").forEach(checked);
        if (c.verdicts.some(v => NEEDS_REPAIR.includes(v.verdict)) && !c.incidents.length) add("Putting it right", "wait");
        for (const i of c.incidents) for (const s of i.steps) add("Repair: " + (STEP[s.step] || s.step));
        if (c.incidents.some(i => i.status === "repaired") && !c.verdicts.some(v => v.verdict === "repaired")) add("Checking the repair", "wait");
        c.verdicts.filter(v => v.verdict === "repaired").forEach(checked);
      }
      // A call-back the caller asked for. The demo dials no one, so say that plainly.
      if (c.callback) add("Call-back for " + c.callback.when + (c.callback.time_given ? ", the time the caller asked for" :
        ", the default time") + ". Not dialled in this demo", "", "office time");
    }
    const list = $("latest-steps");
    if (list.dataset.call !== (c ? c.call_id : "")) { list.replaceChildren(); list.dataset.call = c ? c.call_id : ""; }
    steps.forEach(([text, cls, right], i) => {
      let li = list.children[i];
      if (!li) { li = el("li"); li.append(el("span", "dot"), el("span"), el("span", "ms")); list.append(li); }
      li.children[0].className = "dot " + cls; li.children[1].textContent = text; li.children[2].textContent = right;
    });
    while (list.children.length > steps.length) list.lastChild.remove();

    const cost = $("latest-cost"); cost.replaceChildren(el("h2", "", "What this call cost"));
    if (!c || c.cost_cents == null || going) cost.append(el("p", "", going ? "Shown when the call ends." : "Not reported yet."));
    else {
      const big = el("div", "big", cents(c.cost_cents)); big.append(el("span", "", "for " + (length(c.duration_ms) || "the call"))); cost.append(big);
      const rate = perMinute(c);
      const parts = c.cost_parts || [];
      if (rate && parts.length) {
        const ul = el("ul");
        for (const p of parts) { const li = el("li"); li.append(el("span", "", product(p.product)), el("b", "", cents(p.cents_per_minute) + " a minute")); ul.append(li); }
        const total = el("li", "total"); total.append(el("span", "", "Total"), el("b", "", cents(rate) + " a minute")); ul.append(total);
        cost.append(ul);
      }
    }
    $("latest-promises").replaceChildren(...(c && c.checked ? promises(c, "latest") : []));
  }

  // ---- calling
  function idle(message) {
    live = false; $("hang").hidden = true; button.disabled = false; button.classList.remove("live"); $("lead-go").disabled = false;
    button.lastElementChild.textContent = "Call from this browser";
    if (message !== undefined) status.textContent = message;
    feed();
  }
  async function start(lead) {
    button.disabled = true; $("lead-go").disabled = true; status.textContent = lead ? "Ringing you back…" : "Starting the call…";
    myFault = lead ? "" : $("fault").value || "";
    let call;
    try {
      const r = await fetch("/api/v1/web-call", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tenant, ...(myFault ? { fault: myFault } : {}), ...(lead ? { lead } : {}) }) });
      call = await r.json();
      if (!r.ok) return idle(call.message || "The call could not be started.");
    } catch { return idle("The call could not be started. Check your connection and try again."); }
    try {
      if (!client) {
        const { RetellWebClient } = await import(SDK);
        client = new RetellWebClient();
        client.on("call_started", () => { status.textContent = "Connected. Say hello."; });
        client.on("call_ended", () => idle("Call ended."));
        client.on("agent_start_talking", () => { if (live) status.textContent = "The agent is speaking."; });
        client.on("agent_stop_talking", () => { if (live) status.textContent = "Listening."; });
        client.on("error", () => { client.stopCall(); idle("The call dropped. You can try again."); });
      }
      await client.startCall({ callId: call.call_id, accessToken: call.access_token, transport: call.transport, iceServers: call.ice_servers });
      live = true; myCall = call.call_id; latest([]); location.hash = "#live";
      button.disabled = false; button.classList.add("live"); button.lastElementChild.textContent = "Hang up";
      status.textContent = (lead ? "It is calling you. " : "Connecting… ") + "Allow the microphone if your browser asks.";
    } catch { idle("The call could not connect. Allow the microphone and try again."); }
  }
  const hangUp = () => { if (live && client) { client.stopCall(); idle("Call ended."); $("hang").hidden = true; } };
  button.addEventListener("click", () => live ? hangUp() : start());
  $("hang").addEventListener("click", hangUp);
  $("lead").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (live) return;
    $("lead-go").disabled = true; status.textContent = "Sending the request…";
    try {
      const r = await fetch("/webhook/lead", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tenant, issue: $("issue").value, consent: $("consent").checked, consent_text: $("consent-text").textContent }) });
      const lead = await r.json();
      if (!lead.ok) return idle(lead.message || "The request could not be sent.");
      start(lead.lead);
    } catch { idle("The request could not be sent. Try again in a minute."); }
  });

  score(); feed();
  setInterval(() => { if (!document.hidden) { feed(); score(); sched(); } }, 3000);
