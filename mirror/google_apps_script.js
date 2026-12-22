/**
 * Front Desk Ledger: the Google side of the mirror.
 *
 * Paste this into a Google Sheet (Extensions > Apps Script), set the calendar id below, add the
 * secret as a script property, and deploy it as a web app. docs/MIRROR.md walks through it.
 *
 * The mirror workflow in n8n (W3) posts one booking at a time here. This script writes it to
 * the sheet and the calendar, reads back what it wrote, and answers with that. The drift
 * workflow (W9) asks it to list what the calendar holds.
 *
 * No name, phone number or address is ever sent here. A row is: reference, status, start,
 * end, crew, job type, ZIP.
 */
// The shared secret is not written in this file. Set it once under Project Settings >
// Script properties, as a property named SECRET, with the value of MIRROR_SECRET from your .env.
// Until it is set, every request is refused.
const CALENDAR_ID = 'paste the calendar id here';   // Calendar settings > Integrate calendar
const SHEET_NAME = 'Bookings';
const HEADERS = ['Reference', 'Status', 'Start', 'End', 'Crew', 'Job', 'ZIP', 'Updated'];

function doPost(e) {
  try {
    const secret = PropertiesService.getScriptProperties().getProperty('SECRET');
    if (!secret || !e.parameter.secret || e.parameter.secret !== secret) return json({ ok: false, error: 'unauthorized' });
    const p = JSON.parse(e.postData.contents);
    if (p.action === 'list') return json(list());
    if (!p.ref || (p.kind !== 'calendar' && p.kind !== 'sheet')) return json({ ok: false, error: 'kind and ref are required' });
    const lock = LockService.getScriptLock();
    lock.waitLock(20000);                         // two posts for the same booking must not interleave
    try {
      if (p.kind === 'sheet') return json(sheetUpsert(p));
      return json(p.action === 'delete' ? calendarDelete(p) : calendarUpsert(p));
    } finally {
      lock.releaseLock();
    }
  } catch (err) {
    return json({ ok: false, error: String(err && err.message || err) });
  }
}

function json(o) {
  return ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
}

function sheet() {
  const book = SpreadsheetApp.getActiveSpreadsheet();
  let s = book.getSheetByName(SHEET_NAME);
  if (!s) s = book.insertSheet(SHEET_NAME);
  if (s.getLastRow() === 0) s.appendRow(HEADERS);
  return s;
}

function rowOf(s, ref) {
  const last = s.getLastRow();
  if (last < 2) return 0;
  const refs = s.getRange(2, 1, last - 1, 1).getValues();
  for (let i = 0; i < refs.length; i++) if (String(refs[i][0]) === ref) return i + 2;
  return 0;
}

function sheetUpsert(p) {
  const s = sheet();
  const values = [p.ref, p.status, p.start, p.end, p.crew, p.job_type, "'" + p.zip, new Date().toISOString()];
  let row = rowOf(s, p.ref);
  if (row) s.getRange(row, 1, 1, values.length).setValues([values]);
  else { s.appendRow(values); row = s.getLastRow(); }
  SpreadsheetApp.flush();
  const back = s.getRange(row, 1, 1, 3).getDisplayValues()[0];           // read it back from the sheet
  return { ok: true, external_id: 'row-' + p.ref, readback: { ref: back[0], status: back[1], start: back[2] } };
}

function calendar() {
  const c = CalendarApp.getCalendarById(CALENDAR_ID);
  if (!c) throw new Error('calendar not found, check CALENDAR_ID');
  return c;
}

// The event id for each reference is kept in the script's own properties, so an event that a
// person renamed is still found, and one they deleted is noticed.
function eventFor(ref) {
  const id = PropertiesService.getScriptProperties().getProperty('ev:' + ref);
  if (!id) return null;
  const ev = calendar().getEventById(id);
  return ev || null;
}

function calendarUpsert(p) {
  const start = new Date(p.start), end = new Date(p.end);
  let ev = eventFor(p.ref);
  if (ev) { ev.setTime(start, end); ev.setTitle(p.title); }
  else {
    ev = calendar().createEvent(p.title, start, end, { description: 'Booked by the front desk. Reference ' + p.ref });
    ev.setTag('ref', p.ref);
    PropertiesService.getScriptProperties().setProperty('ev:' + p.ref, ev.getId());
  }
  const back = calendar().getEventById(ev.getId());                      // read it back from the calendar
  return { ok: true, external_id: back.getId(),
           readback: { ref: back.getTag('ref'), status: 'confirmed', start: back.getStartTime().toISOString() } };
}

function calendarDelete(p) {
  const ev = eventFor(p.ref);
  if (ev) ev.deleteEvent();
  PropertiesService.getScriptProperties().deleteProperty('ev:' + p.ref);
  return { ok: true, external_id: 'deleted', readback: { ref: p.ref, status: 'cancelled' } };
}

// Everything in the calendar for the next two weeks. An event without a reference is one a
// person added by hand: the front desk treats that time as busy.
function list() {
  const from = new Date(), to = new Date(from.getTime() + 14 * 24 * 3600 * 1000);
  const events = calendar().getEvents(from, to).filter(function (ev) { return !ev.isAllDayEvent(); }).map(function (ev) {
    return { external_id: ev.getId(), ref: ev.getTag('ref') || null, title: ev.getTitle(),
             start: ev.getStartTime().toISOString(), end: ev.getEndTime().toISOString() };
  });
  const s = sheet(), last = s.getLastRow();
  const rows = last < 2 ? [] : s.getRange(2, 1, last - 1, 3).getDisplayValues().map(function (r) {
    return { ref: r[0], status: r[1], start: r[2] };
  });
  return { ok: true, calendar: events, sheet: rows };
}
