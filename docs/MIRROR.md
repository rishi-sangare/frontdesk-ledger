# The calendar and sheet mirror

Bookings live in Postgres. The mirror copies them to a calendar and a sheet that anyone can
open, so a visitor can see their booking appear somewhere that is not this project's own page.

Two workflows use it:

- **W3 mirror-outbox** sends each booking change and records what the mirror read back.
- **W9 drift-watch** asks the mirror what it holds and compares it with the bookings.

## Without a Google account: the stand-in

Out of the box `MIRROR_URL` is empty and the workflows talk to a stand-in inside the checker
service. It keeps the same rows in its own table and answers the same three actions, so both
workflows run for real. The page says "stand-in" next to the mirror numbers. It is not
reachable from the internet.

## With a Google account (free, no card, about ten minutes)

This uses Google Apps Script, which runs inside a Google Sheet. There is no Google Cloud
project, no service account and no OAuth client to set up.

1. Create a Google account for the demo, or use one you do not mind being public.
2. In Google Calendar, create a calendar called `Brasswick visits`. In its settings, tick
   **Make available to public**. Copy the **Calendar ID** from "Integrate calendar".
3. Create a Google Sheet called `Brasswick bookings`. Share it as **Anyone with the link:
   Viewer**.
4. In the sheet: **Extensions > Apps Script**. Delete what is there and paste the whole of
   [`mirror/google_apps_script.js`](../mirror/google_apps_script.js).
5. At the top of the script set `CALENDAR_ID` to the id from step 2. Then open **Project
   Settings** (the gear on the left), and under **Script properties** add a property named
   `SECRET` with the value of `MIRROR_SECRET` from your `.env` (`make workflows` creates it).
   The secret is kept out of the script's source, and the script refuses everything until it is set.
6. **Deploy > New deployment > Web app.** Execute as: **Me**. Who has access: **Anyone**.
   Google asks you to authorise the script for your calendar and sheet. Copy the web app URL.
7. In `.env` set:

   ```
   MIRROR_URL=https://script.google.com/macros/s/.../exec
   MIRROR_CALENDAR_URL=<the calendar's public URL>
   MIRROR_SHEET_URL=<the sheet's share link>
   ```

8. Run `make workflows`, then `docker compose up -d ledger`. New bookings now go to Google,
   and the page links to the calendar and the sheet.

"Anyone" in step 6 means anyone can reach the URL. The script refuses every request that
does not carry the secret.

## What is sent

Reference, status, start, end, crew, job type and ZIP code. Never a name, a phone number or a
street address.

## When it breaks

The mirror is off the call path. If Google is slow or the script's authorisation expires:

- bookings keep working, because the agent's tools never touch the mirror;
- rows wait in `ops.outbox` and are retried with a doubling backoff from 30 seconds;
- after five failures a row is marked dead and an incident is opened;
- fixing the cause and running `UPDATE ops.outbox SET status = 'pending', attempts = 0,
  next_attempt_at = now() WHERE status = 'dead'` drains the backlog.

## Status

W3 and W9 are tested against the stand-in, including a mirror that fails and recovers. The
Apps Script has not been run against a real Google account yet.
