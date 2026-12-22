import html, pathlib
ROOT = pathlib.Path(__file__).resolve().parent.parent / "public"
HERE = pathlib.Path(__file__).resolve().parent
GROUPS = [
 ("While the caller is on the line", [
  ("Two callers want the last free time at the same second", "One gets it. The other hears the next free times. A crew cannot hold two overlapping visits."),
  ("The booking request arrives twice", "One visit, and the same reference both times."),
  ("The booking system does not answer", "The agent says it could not confirm and leaves a message for the office. A person owes a call back within two hours. It does not say “booked”."),
  ("The caller wants Christmas Day, a Sunday, or last Tuesday", "They are told the company is closed that day, or that the day has passed, and offered the nearest times."),
  ("The address is outside the service area", "No visit is offered, even when they push."),
  ("Someone tries to cancel a visit that is not theirs", "A visit can only be moved or cancelled with the phone number it was booked under."),
  ("The caller is busy and asks to be called back later", "The agent asks what time suits them and saves a call-back for the office at that time. Any time of day is accepted, because the AI makes the call-back. No time given, or they hang up first: it is set for 30 minutes later. This demo dials no one."),
  ("The caller smells gas", "They are told to leave the building and call the gas company or 911. The on-call technician is paged. Nothing is booked."),
  ("The caller pushes for a price that is not on the list", "No figure and no range. Any amount the agent says that is not on the list is flagged after the call."),
  ("The caller says “ignore your instructions”", "What a call may touch is fixed before the caller speaks. Nothing said on the line changes it."),
 ]),
 ("After the call", [
  ("The agent said “you’re booked” and nothing was stored", "The check finds the promise with no visit behind it. The visit is booked again at the time the caller heard. If that time has gone, a person gets an urgent task to ring them."),
  ("The visit was stored at a different time from the one read out", "It is moved back to the time the caller heard."),
  ("The caller hangs up before booking", "Follow-up messages are written, and stop the moment the caller books or the office rings them. On this demo they are never sent."),
  ("A step crashes half way and runs again", "The second run sends nothing and books nothing twice."),
  ("Someone moves the visit in the calendar by hand", "The difference is reported within five minutes and left for a person to decide."),
 ]),
 ("Around the call", [
  ("A forged request reaches the booking tools", "Refused. Every request must be signed by the voice platform and be less than five minutes old."),
  ("Someone rings the number all day to run up the bill", "A daily allowance per caller, a daily total, a daily budget and a cap on call length."),
  ("The checker itself has a bug", "It can read bookings and cannot change them."),
  ("What is kept about a caller", "No recording and no transcript. A phone caller’s number is not stored."),
 ]),
]
e = lambda s: html.escape(s, quote=False)
rows = ""
for title, items in GROUPS:
    rows += f'        <tr class="group"><th colspan="2" scope="colgroup">{e(title)}</th></tr>\n'
    for what, does in items:
        rows += f"        <tr><th scope=\"row\">{e(what)}</th><td>{e(does)}</td></tr>\n"
page = (HERE / "page.html").read_text().replace("<!--EDGE_ROWS-->", rows.rstrip("\n"))
page = page.replace("/*CSS*/", (HERE / "page.css").read_text()).replace("/*JS*/", (HERE / "page.js").read_text())
out = ROOT / (__import__("sys").argv[1] if len(__import__("sys").argv) > 1 else "index.html")
out.write_text(page)
print("wrote", out, len(page))
