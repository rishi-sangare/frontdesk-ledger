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
                 page_on_call: "Paged the on-call technician", take_message: "Took a message for the office" };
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
  const length = (n) => n == null ? null : Math.floor(n / 60000) + "m " + String(Math.round(n % 60000 / 1000)).padStart(2, "0") + "s";

  // ---- which screen
  const VIEWS = ["call", "live", "calls", "safeguards"];
  function route() {
    let v = location.hash.slice(1);
    if (v === "latest") v = "live";
    if (v === "edges") v = "safeguards";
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
    $("dial").hidden = !c.phone;
    if (c.phone) { $("dial-link").textContent = dialable(c.phone); $("dial-link").href = "tel:" + c.phone; }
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
    for (const c of list) { const b = el("button", "", c.name); b.type = "button"; b.dataset.id = c.id; b.addEventListener("click", () => { if (!live) pick(c.id); }); bar.append(b); }
    bar.hidden = list.length < 2;
    pick(tenant);
  }).catch(() => {});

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
      const beat = s.checker_last_seen_seconds_ago;
      $("beat").textContent = beat == null ? "Checker: not seen yet" : beat < 90 ? "Checker: running" : "Checker: silent for " + Math.round(beat / 60) + " min";
    } catch { $("beat").textContent = "Checker: offline"; }
  }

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
    if (v.kind === "callback") return "The agent promised a call back.";
    if (v.kind === "price") return "The agent quoted a price.";
    return "The agent said it was " + v.kind + ".";
  }
  // One word for how a call ended up, for the list.
  function result(c) {
    if (!c.ended_at && !c.checked) return ["In progress", ""];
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
      latest(all);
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
    if (!c && !waitingForMine) c = calls.find(x => x.origin !== "simulated"
      && Date.now() - new Date(x.ended_at || x.started_at || x.created_at) < RECENT_MS) || null;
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
      add("Call answered" + (c.e2e_p50 ? ". It replies in about " + ms(c.e2e_p50) : ""));
      for (const t of c.tools) add((TOOL[t.tool] || words(t.tool)) + (t.ok ? "" : ", it failed"), t.ok ? "" : "bad", t.ms + " ms");
      if (going) add(c.tools.length ? "Call in progress" : "Talking", "wait");
      else if (!c.checked) add("Call ended. Checking what was promised", "wait");
      else {
        if (!c.verdicts.length) add("Checked: nothing was promised");
        for (const v of c.verdicts) add("Checked: " + VERDICT[v.verdict].toLowerCase() + ". " + v.reason, NEEDS_REPAIR.includes(v.verdict) ? "bad" : "");
        if (c.verdicts.some(v => NEEDS_REPAIR.includes(v.verdict)) && !c.incidents.length) add("Putting it right", "wait");
        for (const i of c.incidents) for (const s of i.steps) add("Repair: " + (STEP[s.step] || s.step));
        if (c.incidents.some(i => i.status === "repaired") && !c.verdicts.some(v => v.verdict === "repaired")) add("Checking the repair", "wait");
      }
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
    button.textContent = "Call from this browser";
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
        client.on("error", () => { client.stopCall(); idle("The call dropped. You can try again."); });
      }
      await client.startCall({ callId: call.call_id, accessToken: call.access_token, transport: call.transport, iceServers: call.ice_servers });
      live = true; myCall = call.call_id; latest([]); location.hash = "#live";
      button.disabled = false; button.classList.add("live"); button.textContent = "Hang up";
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
  setInterval(() => { if (!document.hidden) { feed(); score(); } }, 3000);
